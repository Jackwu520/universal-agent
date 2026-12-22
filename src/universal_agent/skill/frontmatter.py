"""SKILL.md frontmatter 的 YAML 子集解析器。

为什么不引入 PyYAML：本项目的运行依赖里没有它，而技能 frontmatter 只是
**元数据**——需要支持标准写法（多行块、列表、嵌套映射、flow 集合、引号、
注释），不需要 YAML 的全部能力（锚点、别名、自定义标签、多文档流）。

支持的子集：

- 映射 `key: value`，按缩进嵌套；
- 块序列 `- item`，以及 `- key: value` 组成的对象列表；
- 块标量 `|` `|-` `|+` `>` `>-` `>+`（含缩进指示数字，如 `|2`）；
- flow 序列 `[a, b]`、flow 映射 `{a: 1, b: "x"}`；
- 单引号 / 双引号标量（含常见转义），普通标量的续行折行；
- `#` 注释（只在引号外、且前面是空白时生效）；
- 标量类型：null / bool / int / float / string。

不支持的写法（锚点、别名、标签、制表符缩进、未闭合引号或括号）会抛出
`FrontmatterError`，绝不静默猜——技能说明会整段进入 system prompt，解析错了
比报错更糟。
"""

from __future__ import annotations

import re
from typing import Any


class FrontmatterError(ValueError):
    """frontmatter 不合法。调用方负责包装成带 location 的 `SkillError`。"""


_INT = re.compile(r"^[-+]?\d+$")
_FLOAT = re.compile(r"^[-+]?(?:\d+\.\d*|\.\d+)(?:[eE][-+]?\d+)?$")
_BLOCK_HEADER = re.compile(r"^([|>])([+-]?)(\d?)([+-]?)$")
_KEY_LINE = re.compile(r"^([^\s:#][^:]*):(?:\s+(.*))?$")


def parse_yaml_frontmatter(raw: str) -> dict[str, Any]:
    """解析 frontmatter 文本（不含 `---` 分隔行），返回顶层映射。"""
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    parser = _Parser(lines)
    data = parser.parse()
    if not isinstance(data, dict):
        raise FrontmatterError("frontmatter 顶层必须是 key: value 映射")
    return data


class _Parser:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.n = len(lines)
        self.i = 0

    # —— 行工具 ——

    def _skip_blank(self) -> None:
        while self.i < self.n and self._blank_or_comment(self.lines[self.i]):
            self.i += 1

    @staticmethod
    def _blank_or_comment(line: str) -> bool:
        stripped = line.strip()
        return not stripped or stripped.startswith("#")

    @staticmethod
    def _indent_of(line: str) -> int:
        prefix = line[: len(line) - len(line.lstrip(" \t"))]
        if "\t" in prefix:
            raise FrontmatterError("缩进不能使用制表符（Tab），请用空格")
        return len(prefix)

    # —— 主流程 ——

    def parse(self) -> Any:
        self._skip_blank()
        if self.i >= self.n:
            return {}
        first = self.lines[self.i]
        indent = self._indent_of(first)
        value = self._parse_block(indent)
        self._skip_blank()
        if self.i < self.n:
            raise FrontmatterError(f"无法解析的行：{self.lines[self.i].strip()!r}")
        return value

    def _parse_block(self, indent: int) -> Any:
        self._skip_blank()
        if self.i >= self.n:
            return None
        line = self.lines[self.i]
        content = line.strip()
        if self._indent_of(line) < indent:
            return None
        if content == "-" or content.startswith("- "):
            return self._parse_sequence(indent)
        return self._parse_mapping(indent)

    def _parse_mapping(self, indent: int, *, first_key_line: str | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {}
        pending = first_key_line
        while True:
            if pending is not None:
                line = pending
                pending = None
            else:
                self._skip_blank()
                if self.i >= self.n:
                    break
                line = self.lines[self.i]
                if self._indent_of(line) != indent:
                    if self._indent_of(line) < indent:
                        break
                    raise FrontmatterError(f"缩进不一致：{line.strip()!r}")
            content = line.strip()
            if content == "-" or content.startswith("- "):
                if pending is not None:
                    raise FrontmatterError("列表项不能作为映射的键")
                break
            key, rest = _split_key(content)
            self.i += 1
            value = self._parse_value(rest, indent)
            if key in result:
                raise FrontmatterError(f"重复的键：{key!r}")
            result[key] = value
        return result

    def _parse_sequence(self, indent: int) -> list[Any]:
        items: list[Any] = []
        while True:
            self._skip_blank()
            if self.i >= self.n:
                break
            line = self.lines[self.i]
            if self._indent_of(line) != indent:
                if self._indent_of(line) < indent:
                    break
                raise FrontmatterError(f"缩进不一致：{line.strip()!r}")
            content = line.strip()
            if not (content == "-" or content.startswith("- ")):
                break
            rest = content[1:].strip()
            self.i += 1
            if not rest:
                # `-` 后面换行：下一层块作为这一项
                self._skip_blank()
                if self.i < self.n and self._indent_of(self.lines[self.i]) > indent:
                    child_indent = self._indent_of(self.lines[self.i])
                    items.append(self._parse_block(child_indent))
                else:
                    items.append(None)
                continue
            if _looks_like_key(rest):
                # `- key: value` 且后续键与 key 对齐：把第一个键当映射开头
                item_indent = indent + (len(content) - len(rest))
                key, value_rest = _split_key(rest)
                # 后续行的缩进只要 > indent 就属于这个对象
                child_indent = self._next_item_indent(indent, item_indent)
                entry: dict[str, Any] = {}
                self._assign_entry(entry, key, value_rest, item_indent)
                while True:
                    self._skip_blank()
                    if self.i >= self.n:
                        break
                    nxt = self.lines[self.i]
                    nxt_indent = self._indent_of(nxt)
                    if nxt_indent <= indent:
                        break
                    if nxt_indent != child_indent:
                        raise FrontmatterError(f"缩进不一致：{nxt.strip()!r}")
                    ncontent = nxt.strip()
                    if ncontent == "-" or ncontent.startswith("- "):
                        raise FrontmatterError("列表项下不能直接再跟列表项")
                    k2, r2 = _split_key(ncontent)
                    self.i += 1
                    self._assign_entry(entry, k2, r2, child_indent)
                items.append(entry)
                continue
            items.append(self._parse_inline(rest, indent))
        return items

    def _next_item_indent(self, item_indent: int, default: int) -> int:
        """对象列表项的后续键缩进：优先看下一行的实际缩进，否则用默认列。"""
        probe = self.i
        while probe < self.n and self._blank_or_comment(self.lines[probe]):
            probe += 1
        if probe < self.n:
            candidate = self._indent_of(self.lines[probe])
            if candidate > item_indent:
                return candidate
        return default

    def _assign_entry(self, entry: dict[str, Any], key: str, rest: str, indent: int) -> None:
        if key in entry:
            raise FrontmatterError(f"重复的键：{key!r}")
        entry[key] = self._parse_value(rest, indent)

    def _parse_value(self, rest: str, parent_indent: int) -> Any:
        """解析 `key:` 后面的值；可能消费后续缩进行。"""
        rest = rest.strip()
        header = _BLOCK_HEADER.match(rest)
        if header:
            return self._parse_block_scalar(parent_indent, header)
        if rest == "":
            self._skip_blank()
            if self.i >= self.n:
                return None
            next_indent = self._indent_of(self.lines[self.i])
            if next_indent <= parent_indent:
                return None
            return self._parse_block(next_indent)
        value = self._parse_inline(rest, parent_indent)
        # YAML 允许普通标量续行（缩进更深、不是键/列表/块标记）
        if not rest.startswith(("[", "{", '"', "'")):
            self._append_plain_continuation(value, parent_indent)
        return value

    def _append_plain_continuation(self, value: Any, parent_indent: int) -> Any:
        if not isinstance(value, str):
            return value
        parts = [value]
        while True:
            probe = self.i
            while probe < self.n and not self.lines[probe].strip():
                probe += 1
            if probe >= self.n:
                break
            line = self.lines[probe]
            indent = self._indent_of(line)
            if indent <= parent_indent:
                break
            content = line.strip()
            if content.startswith("#"):
                break
            if content == "-" or content.startswith("- ") or _looks_like_key(content):
                break
            parts.append(_strip_comment(content))
            self.i = probe + 1
        return " ".join(part for part in parts if part)

    def _parse_block_scalar(self, parent_indent: int, header: re.Match[str]) -> str:
        style, chomp1, digits, chomp2 = header.groups()
        if chomp1 and chomp2:
            raise FrontmatterError("块标量的 chomping 标记重复")
        chomp = chomp1 or chomp2 or ""
        explicit_indent = int(digits) if digits else 0
        collected: list[str] = []
        base_indent: int | None = None
        while self.i < self.n:
            line = self.lines[self.i]
            if not line.strip():
                collected.append("")
                self.i += 1
                continue
            indent = self._indent_of(line)
            if base_indent is None:
                expected = parent_indent + explicit_indent if explicit_indent else None
                if indent <= parent_indent:
                    break
                base_indent = expected if expected is not None else indent
                if indent < base_indent:
                    break
            if indent < base_indent:
                break
            collected.append(line[base_indent:])
            self.i += 1
        # 去掉末尾纯空行（chomping 单独处理）
        trailing_newlines = 0
        while collected and collected[-1] == "":
            collected.pop()
            trailing_newlines += 1
        if style == "|":
            body = "\n".join(collected)
        else:
            # folded：相邻普通行用空格连接，空行保留为换行
            paragraphs: list[str] = []
            current: list[str] = []
            for item in collected:
                if item == "":
                    paragraphs.append(" ".join(current))
                    current = []
                else:
                    current.append(item.strip())
            paragraphs.append(" ".join(current))
            body = "\n".join(paragraphs)
        if not body:
            return "" if chomp != "+" else "\n" * trailing_newlines
        if chomp == "-":
            return body
        if chomp == "+":
            return body + "\n" * (trailing_newlines + 1)
        return body + "\n"

    def _parse_inline(self, text: str, indent: int) -> Any:
        text = text.strip()
        if text.startswith(("[", "{")):
            value, consumed = _parse_flow(text)
            if consumed != len(text):
                leftover = text[consumed:].strip()
                if leftover and not leftover.startswith("#"):
                    raise FrontmatterError(f"flow 集合后有多余内容：{leftover!r}")
            return value
        if text.startswith(('"', "'")):
            value, consumed = _parse_quoted(text)
            leftover = text[consumed:].strip()
            if leftover and not leftover.startswith("#"):
                raise FrontmatterError(f"引号后有多余内容：{leftover!r}")
            return value
        cleaned = _strip_comment(text)
        return _coerce_plain(cleaned)


# —— 标量/集合工具 ——


def _looks_like_key(text: str) -> bool:
    if text.startswith(("[", "{", '"', "'")):
        return False
    return bool(_KEY_LINE.match(text)) or (":" in text and not text.split(":", 1)[0].endswith("\\"))


def _split_key(content: str) -> tuple[str, str]:
    """把 `key: rest` 拆开；键可以是带引号的。找不到冒号就报错。"""
    if content.startswith(('"', "'")):
        key, consumed = _parse_quoted(content)
        rest = content[consumed:].lstrip()
        if not rest.startswith(":"):
            raise FrontmatterError(f"缺少冒号：{content!r}")
        return key, rest[1:].strip()
    if ":" not in content:
        raise FrontmatterError(f"不是 key: value 形式：{content!r}")
    key, _, tail = content.partition(":")
    key = key.strip()
    if not key:
        raise FrontmatterError(f"键为空：{content!r}")
    if tail and not tail[0].isspace():
        # YAML 里 `key:value`（冒号后无空格）会被当成普通标量；frontmatter 只有映射，
        # 因此这里明确报错而不是猜。
        raise FrontmatterError(f"冒号后需要空格：{content!r}")
    rest = tail.strip()
    return key, rest


def _strip_comment(text: str) -> str:
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == "#" and (i == 0 or text[i - 1].isspace()):
            return text[:i].rstrip()
        i += 1
    return text.strip()


def _parse_quoted(text: str) -> tuple[str, int]:
    quote = text[0]
    if quote == "'":
        i = 1
        out: list[str] = []
        while i < len(text):
            ch = text[i]
            if ch == "'":
                if i + 1 < len(text) and text[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                return "".join(out), i + 1
            out.append(ch)
            i += 1
        raise FrontmatterError("单引号未闭合")
    i = 1
    out = []
    escapes = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "/": "/", "0": "\0"}
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            if i + 1 >= len(text):
                raise FrontmatterError("双引号里的转义不完整")
            nxt = text[i + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
                continue
            if nxt in ("u", "U"):
                size = 4 if nxt == "u" else 8
                digits = text[i + 2 : i + 2 + size]
                if len(digits) != size or not all(c in "0123456789abcdefABCDEF" for c in digits):
                    raise FrontmatterError("双引号里的 Unicode 转义不合法")
                out.append(chr(int(digits, 16)))
                i += 2 + size
                continue
            if nxt == "x":
                digits = text[i + 2 : i + 4]
                if len(digits) != 2 or not all(c in "0123456789abcdefABCDEF" for c in digits):
                    raise FrontmatterError("双引号里的十六进制转义不合法")
                out.append(chr(int(digits, 16)))
                i += 4
                continue
            raise FrontmatterError(f"不支持的转义序列：\\{nxt}")
        if ch == '"':
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    raise FrontmatterError("双引号未闭合")


def _parse_flow(text: str) -> tuple[Any, int]:
    """解析 flow 集合，返回 (值, 消费到的下标)。"""
    if text[0] == "[":
        close = "]"
        items: list[Any] = []
    else:
        close = "}"
        items = []
    i = 1
    result: Any = items
    mapping: dict[str, Any] = {}
    n = len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i < n and text[i] == close:
            if mapping:
                result = mapping
            return result, i + 1
        if i >= n:
            raise FrontmatterError("flow 集合未闭合")
        # 读取一个条目（引号/嵌套/普通直到逗号或结尾括号）
        start = i
        entries: list[tuple[Any, int]] = []
        value, next_i = _parse_flow_entry(text, i, close)
        entries.append((value, next_i))
        i = next_i
        if close == "}":
            if not isinstance(value, tuple) or len(value) != 2:
                raise FrontmatterError("flow 映射的条目必须是 key: value")
            key, val = value
            mapping[str(key)] = val
        else:
            items.append(value)
        while i < n and text[i].isspace():
            i += 1
        if i < n and text[i] == ",":
            i += 1
            continue
        if i < n and text[i] == close:
            result = mapping if close == "}" else items
            return result, i + 1
        if i < n:
            raise FrontmatterError(f"flow 集合里出现意外字符：{text[i]!r}（起始位置 {start}）")
    raise FrontmatterError("flow 集合未闭合")


def _parse_flow_entry(text: str, i: int, close: str) -> tuple[Any, int]:
    n = len(text)
    while i < n and text[i].isspace():
        i += 1
    if i < n and text[i] in "[{":
        sub, consumed = _parse_flow(text[i:])
        # 映射里嵌套集合后面可能还有 `: value` 吗？作为键不常见，先返回
        return sub, i + consumed
    if i < n and text[i] in "\"'":
        value, consumed = _parse_quoted(text[i:])
        j = i + consumed
        while j < n and text[j].isspace():
            j += 1
        if close == "}" and j < n and text[j] == ":":
            nested, end = _parse_flow_entry(text, j + 1, close)
            return (value, nested), end
        return value, j
    # 普通条目：读到顶层逗号/闭括号
    j = i
    depth = 0
    while j < n:
        ch = text[j]
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            if depth == 0:
                break
            depth -= 1
        elif ch == "," and depth == 0:
            break
        j += 1
    chunk = text[i:j].strip()
    if close == "}" and ":" in chunk:
        key, _, raw = chunk.partition(":")
        return (key.strip().strip("\"'"), _coerce_plain(raw.strip().strip("\"'"))), j
    return _coerce_plain(chunk), j


def _coerce_plain(text: str) -> Any:
    text = text.strip()
    if text == "":
        return ""
    lowered = text.lower()
    if lowered in ("null", "~"):
        return None
    if lowered in ("true", "yes", "on"):
        return True
    if lowered in ("false", "no", "off"):
        return False
    if _INT.match(text):
        try:
            return int(text)
        except ValueError:
            return text
    if _FLOAT.match(text):
        try:
            return float(text)
        except ValueError:
            return text
    return text
