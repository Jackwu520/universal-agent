"""`code_outline`：跨语言源码大纲（只读定位）+ 可选的分节注释维护。

为什么需要它：大文件用 `read_file` 一屏屏翻，模型找函数/类/分节只能靠 grep 猜；
`code_outline` 先给一张「分节导航 + 符号索引」（都带行号），让模型按
「分节 → 符号 → read_file 对应行段」三步定位，而不是把整份源码塞进上下文。

实现只用标准库正则，不引入 tree-sitter（少一个 C 扩展安装面；语言规则集中在
`_LANG_RULES`，JS/TS 走专用规则，Markdown 标题直接当分节）。解析是纯函数
（`outline_for_language` / `format_outline_text` / `plan_section_comments` /
`apply_section_edits`），工具只负责路径监狱、二进制闸门与落盘。

`action="maintain"` 才写文件：按调用方给的语义分区（标题 + 符号名）把
`// ===== 标题 =====` 这类分节注释插到该分区首个符号的文档注释块之前；
幂等（已有分节注释的符号跳过）、标题单行限长（防注入）、只写合法 UTF-8 且保留
原换行符/BOM。它是写动作：`danger_when` 对 maintain 返回 WRITE，read 返回 READ；
`parallel_when` 只允许 read 并行。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.execution.local import ExecError, LocalExecution
from universal_agent.tool.execution.sniff import PROBE_BYTES, sniff_bytes
from universal_agent.tool.types import (
    ResultPolicy,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

DEFAULT_OUTLINE_LIMIT = 200
MAX_OUTLINE_LIMIT = 500
MAX_OUTLINE_SECTIONS = 20
# 大纲只输出结构（分节/符号/行号）不返回正文，但解析仍要整读：2 MB 源码约数万行，
# 足够覆盖常规单文件；超过只解析开头并在结果里明确标注（行号仍从文件头起算）。
MAX_OUTLINE_BYTES = 2 * 1024 * 1024
_SECTION_TITLE_MAX = 120
_ASCII = re.ASCII


@dataclass(frozen=True, slots=True)
class _LangRule:
    label: str
    line_comment: str | None
    block_comment: tuple[str, str] | None
    functions: tuple[re.Pattern[str], ...] = ()
    classes: tuple[re.Pattern[str], ...] = ()
    heading_as_section: bool = False


@dataclass(frozen=True, slots=True)
class OutlineSection:
    n: int
    title: str


@dataclass(frozen=True, slots=True)
class OutlineSymbol:
    n: int
    type: str
    name: str


@dataclass(frozen=True, slots=True)
class CodeOutline:
    lines: int
    sections: list[OutlineSection]
    symbols: list[OutlineSymbol]
    language: str


@dataclass(frozen=True, slots=True)
class SectionEdit:
    line: int
    text: str


# ————————————————————————— 正则：通用分节注释与语言规则 —————————————————————————

# 通用分节注释：任意行注释符 + 3+ 个 =/- + 标题 + 可选尾部装饰 + 可选块注释收尾。
_RE_SECTION_GENERIC = re.compile(
    r"^\s*(?://|#|;|--|<!--|/\*)\s*([=-])\1{2,}\s*(.+?)\s*(?:\1{3,})?\s*(?:-->|\*/)?\s*$",
    _ASCII,
)
# Markdown 标题直接当分节。
_RE_HEADING = re.compile(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$", _ASCII)

# JS/TS 专用规则（与 `file-outline` 口径一致：function / 箭头函数 / case）。
_RE_JS_SECTION = re.compile(r"^\s*//[\s]*([=-])\1{2,}\s*(.+?)\s*(?:\1{3,})?\s*$", _ASCII)
_RE_JS_FUNC = re.compile(
    r"^\s{0,4}(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", _ASCII
)
_RE_JS_ARROW_HEAD = re.compile(
    r"^\s{0,4}(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\(", _ASCII
)
_RE_JS_CASE = re.compile(r"^\s*case\s+['\"]([\w-]+)['\"]\s*:", _ASCII)


def _c_like_fn() -> re.Pattern[str]:
    """C 系函数声明：类型 + 名字 + 参数，排除 if/for/return 等控制关键字。"""
    return re.compile(
        r"^\s{0,4}(?!(?:if|for|while|switch|return|catch|else|new|delete|sizeof)\b)"
        r"(?:[\w<>\[\]?.*]+\s+)+([A-Za-z_]\w*)\s*\([^;{]*\)\s*"
        r"(?:throws\s+[\w\s,.]*)?\{?\s*$",
        _ASCII,
    )


def _c_like_class() -> re.Pattern[str]:
    """C 系类/结构/接口/枚举声明。"""
    return re.compile(
        r"^\s{0,4}(?:(?:public|private|internal|abstract|final|sealed|static)\s+)*"
        r"(?:class|struct|interface|enum)\s+([A-Za-z_]\w*)",
        _ASCII,
    )


_C_LIKE_FN = _c_like_fn()
_C_LIKE_CLASS = _c_like_class()

_LANG_RULES: dict[str, _LangRule] = {
    "javascript": _LangRule("JavaScript", "//", None),
    "typescript": _LangRule("TypeScript", "//", None),
    "go": _LangRule(
        "Go",
        "//",
        None,
        functions=(re.compile(r"^\s{0,4}func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(", _ASCII),),
        classes=(re.compile(r"^\s{0,4}type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b", _ASCII),),
    ),
    "python": _LangRule(
        "Python",
        "#",
        None,
        functions=(re.compile(r"^\s{0,4}(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(", _ASCII),),
        classes=(re.compile(r"^\s{0,4}class\s+([A-Za-z_]\w*)", _ASCII),),
    ),
    "java": _LangRule("Java", "//", None, functions=(_C_LIKE_FN,), classes=(_C_LIKE_CLASS,)),
    "c": _LangRule("C", "//", None, functions=(_C_LIKE_FN,), classes=(_C_LIKE_CLASS,)),
    "cpp": _LangRule("C++", "//", None, functions=(_C_LIKE_FN,), classes=(_C_LIKE_CLASS,)),
    "csharp": _LangRule("C#", "//", None, functions=(_C_LIKE_FN,), classes=(_C_LIKE_CLASS,)),
    "swift": _LangRule("Swift", "//", None, functions=(_C_LIKE_FN,), classes=(_C_LIKE_CLASS,)),
    "kotlin": _LangRule("Kotlin", "//", None, functions=(_C_LIKE_FN,), classes=(_C_LIKE_CLASS,)),
    "rust": _LangRule(
        "Rust",
        "//",
        None,
        functions=(
            re.compile(
                r"^\s{0,4}(?:pub(?:\([^)]*\))?\s+)?"
                r"(?:async\s+|unsafe\s+|const\s+|extern\s+)*fn\s+([A-Za-z_]\w*)\s*\(",
                _ASCII,
            ),
        ),
        classes=(
            re.compile(r"^\s{0,4}(?:pub\s+)?(?:struct|enum|trait|impl)\s+([A-Za-z_]\w*)", _ASCII),
        ),
    ),
    "ruby": _LangRule(
        "Ruby",
        "#",
        None,
        functions=(re.compile(r"^\s{0,4}def\s+([A-Za-z_]\w*[?!]?)", _ASCII),),
        classes=(re.compile(r"^\s{0,4}class\s+([A-Za-z_]\w*)", _ASCII),),
    ),
    "php": _LangRule(
        "PHP",
        "//",
        None,
        functions=(
            re.compile(
                r"^\s{0,4}(?:(?:public|private|protected|static|final|abstract)\s+)*"
                r"function\s+([A-Za-z_]\w*)\s*\(",
                _ASCII,
            ),
        ),
        classes=(re.compile(r"^\s{0,4}(?:abstract\s+|final\s+)?class\s+([A-Za-z_]\w*)", _ASCII),),
    ),
    "sql": _LangRule(
        "SQL",
        "--",
        None,
        functions=(
            re.compile(
                r"^\s{0,4}CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE)\s+(\w+)",
                _ASCII | re.IGNORECASE,
            ),
        ),
    ),
    "shell": _LangRule(
        "Shell",
        "#",
        None,
        functions=(
            re.compile(r"^\s{0,4}(?:function\s+)?([A-Za-z_]\w*)\s*\(\)\s*\{", _ASCII),
            re.compile(r"^\s{0,4}function\s+([A-Za-z_]\w*)", _ASCII),
        ),
    ),
    "markdown": _LangRule("Markdown", "<!--", ("<!--", "-->"), heading_as_section=True),
    "html": _LangRule("HTML", "<!--", ("<!--", "-->")),
    "xml": _LangRule("XML", "<!--", ("<!--", "-->")),
    "yaml": _LangRule("YAML", "#", None),
    "plaintext": _LangRule("纯文本", "#", None),
}

_EXT_LANG: dict[str, str] = {
    "js": "javascript",
    "jsx": "javascript",
    "mjs": "javascript",
    "cjs": "javascript",
    "ts": "typescript",
    "tsx": "typescript",
    "go": "go",
    "py": "python",
    "pyw": "python",
    "java": "java",
    "c": "c",
    "h": "c",
    "cpp": "cpp",
    "cc": "cpp",
    "cxx": "cpp",
    "hpp": "cpp",
    "cs": "csharp",
    "rs": "rust",
    "rb": "ruby",
    "php": "php",
    "swift": "swift",
    "kt": "kotlin",
    "kts": "kotlin",
    "sql": "sql",
    "sh": "shell",
    "bash": "shell",
    "zsh": "shell",
    "md": "markdown",
    "markdown": "markdown",
    "html": "html",
    "htm": "html",
    "xml": "xml",
    "svg": "xml",
    "yaml": "yaml",
    "yml": "yaml",
}

# `language` 参数同时接受语言 id 与常见扩展名/简称（模型常写 py / ts / js）。
_LANG_ALIASES: dict[str, str] = {**_EXT_LANG, "markdown": "markdown", "plaintext": "plaintext"}


# ————————————————————————— 解析（纯函数） —————————————————————————


def detect_language(path: str) -> tuple[str, str]:
    """按扩展名识别语言，返回 `(语言 id, 展示名)`；未识别回退 `plaintext`。"""
    name = str(path or "").replace("\\", "/").rsplit("/", 1)[-1]
    dot = name.rfind(".")
    ext = name[dot + 1 :].lower() if dot >= 0 else ""
    lang_id = _EXT_LANG.get(ext, "plaintext")
    return lang_id, _LANG_RULES[lang_id].label


def _scan_generic(
    text: str, rule: _LangRule
) -> tuple[int, list[OutlineSection], list[OutlineSymbol]]:
    """通用语言扫描：分节注释 + 函数/类声明（类先于函数，与参考实现同序）。"""
    lines = text.split("\n")
    sections: list[OutlineSection] = []
    symbols: list[OutlineSymbol] = []
    for index, line in enumerate(lines):
        n = index + 1
        sec = _RE_SECTION_GENERIC.match(line)
        if sec:
            title = re.sub(r"[=-]{3,}\s*$", "", sec.group(2)).strip()
            if title:
                sections.append(OutlineSection(n=n, title=title))
            continue
        matched = False
        for pattern in rule.classes:
            m = pattern.match(line)
            if m:
                symbols.append(OutlineSymbol(n=n, type="class", name=m.group(1)))
                matched = True
                break
        if matched:
            continue
        for pattern in rule.functions:
            m = pattern.match(line)
            if m:
                symbols.append(OutlineSymbol(n=n, type="function", name=m.group(1)))
                break
    if rule.heading_as_section:
        for index, line in enumerate(lines):
            m = _RE_HEADING.match(line)
            if m:
                sections.append(OutlineSection(n=index + 1, title=m.group(1)))
        sections.sort(key=lambda item: item.n)
    return len(lines), sections, symbols


def _is_arrow_init(lines: list[str], idx: int) -> bool:
    """判定箭头函数：本行以 `;` 结束且无 `=>` 是普通表达式初始化；否则向后找 `=>`。"""
    first = lines[idx]
    if ";" in first and "=>" not in first:
        return False
    return any("=>" in line for line in lines[idx : idx + 8])


def _scan_js(text: str) -> tuple[int, list[OutlineSection], list[OutlineSymbol]]:
    lines = text.split("\n")
    sections: list[OutlineSection] = []
    symbols: list[OutlineSymbol] = []
    for index, line in enumerate(lines):
        n = index + 1
        sec = _RE_JS_SECTION.match(line)
        if sec:
            title = re.sub(r"[=-]{3,}\s*$", "", sec.group(2)).strip()
            if title:
                sections.append(OutlineSection(n=n, title=title))
            continue
        fn = _RE_JS_FUNC.match(line)
        if fn:
            symbols.append(OutlineSymbol(n=n, type="function", name=fn.group(1)))
            continue
        arrow = _RE_JS_ARROW_HEAD.match(line)
        if arrow and _is_arrow_init(lines, index):
            symbols.append(OutlineSymbol(n=n, type="arrow", name=arrow.group(1)))
            continue
        case = _RE_JS_CASE.match(line)
        if case:
            symbols.append(OutlineSymbol(n=n, type="case", name=case.group(1)))
    return len(lines), sections, symbols


def outline_for_language(text: str, lang_id: str) -> CodeOutline:
    """解析源码大纲；未知语言按 `plaintext` 处理（不报错，仍做通用分节/符号猜测）。"""
    language = lang_id if lang_id in _LANG_RULES else "plaintext"
    rule = _LANG_RULES[language]
    if language in ("javascript", "typescript"):
        lines, sections, symbols = _scan_js(text)
    else:
        lines, sections, symbols = _scan_generic(text, rule)
    return CodeOutline(lines=lines, sections=sections, symbols=symbols, language=language)


# ————————————————————————— 渲染（纯函数） —————————————————————————


def _render_outline(
    src_path: str,
    outline: CodeOutline,
    *,
    sections_only: bool = False,
    offset: int = 0,
    limit: int | None = DEFAULT_OUTLINE_LIMIT,
    section: str | None = None,
) -> tuple[str, int, int]:
    """把大纲渲染成给模型看的紧凑文本；返回 `(文本, 本页符号数, 过滤后符号总数)`。"""
    raw_limit = DEFAULT_OUTLINE_LIMIT if limit is None else round(limit)
    if raw_limit == 0:
        raw_limit = 1
    page_limit = max(1, min(MAX_OUTLINE_LIMIT, raw_limit))
    page_offset = max(0, round(offset or 0))
    needle = (section or "").strip()

    # 分节导航带序号（1 基），始终全量——分节是模型选段的依据，且通常只有几十条。
    rows: list[tuple[int, int, int, str]] = []
    for index, item in enumerate(outline.sections):
        end = (
            outline.sections[index + 1].n - 1
            if index + 1 < len(outline.sections)
            else outline.lines
        )
        rows.append((index + 1, item.n, end, item.title))

    scoped = outline.symbols
    matched_rows: list[tuple[int, int, int, str]] = []
    if needle:
        folded = needle.lower()
        matched_rows = [row for row in rows if folded in row[3].lower()]
        ranges = [(row[1], row[2]) for row in matched_rows]
        scoped = [sym for sym in outline.symbols if any(a <= sym.n <= b for a, b in ranges)]

    out: list[str] = [f"# {src_path} · 大纲"]
    filter_note = f"（已按分节「{needle}」过滤）" if needle else ""
    out.append(
        f"共 {outline.lines} 行；分节 {len(outline.sections)} 个，"
        f"符号 {len(outline.symbols)} 个{filter_note}。"
    )
    out.append("定位顺序：先看分节找大区 → 再看符号找具体函数 → 最后 read_file 对应行段。")
    out.append(
        f"分页：符号索引默认每页 {page_limit} 条（上限 {MAX_OUTLINE_LIMIT}），"
        "用 offset 续取；section 传分节标题子串可只看某段。"
    )
    out.append("")
    out.append("## 分节导航（序号 · 起始行-结束行 · 标题）")
    for idx, start, end, title in rows:
        out.append(f"{idx}. {start}-{end}  {title}")
    if not rows:
        out.append("（无分节注释）")

    if sections_only:
        out.append("")
        out.append("（sectionsOnly：本次不列符号索引）")
        return "\n".join(out), 0, len(scoped)

    out.append("")
    if needle and not matched_rows:
        out.append("## 符号索引")
        out.append(
            f"没有标题包含「{needle}」的分节。可选分节见上方导航，把 section 换成其中的标题文字。"
        )
        return "\n".join(out), 0, len(scoped)

    out.append("## 符号索引（行号 · 类型 · 名称）")
    shown = scoped[page_offset : page_offset + page_limit]
    for sym in shown:
        out.append(f"{sym.n}  {sym.type}  {sym.name}")
    if not shown:
        out.append("（本页无符号——offset 超出范围，或该分节内没有浅层符号）")
    scope_note = f"（分节「{needle}」内）" if needle else ""
    out.append(
        f"本次返回 {len(shown)} 条 / 共 {len(scoped)} 条{scope_note} / "
        f"offset={page_offset} / limit={page_limit}。"
    )
    if page_offset + len(shown) < len(scoped):
        keep = f"（section 保持「{needle}」）" if needle else ""
        out.append(f"未取完：用 offset={page_offset + len(shown)} 续取{keep}。")
    return "\n".join(out), len(shown), len(scoped)


def format_outline_text(
    src_path: str,
    outline: CodeOutline,
    *,
    sections_only: bool = False,
    offset: int = 0,
    limit: int | None = DEFAULT_OUTLINE_LIMIT,
    section: str | None = None,
) -> str:
    """渲染大纲文本（`_render_outline` 的纯字符串入口，便于测试与复用）。"""
    return _render_outline(
        src_path,
        outline,
        sections_only=sections_only,
        offset=offset,
        limit=limit,
        section=section,
    )[0]


# ————————————————————————— 分节维护（纯计算 + 应用） —————————————————————————


def format_section_line(rule: _LangRule, title: str) -> str:
    """按语言生成一条分节注释行（不含缩进）。"""
    if rule.block_comment is not None:
        return f"{rule.block_comment[0]} ===== {title} ===== {rule.block_comment[1]}"
    return f"{rule.line_comment or '#'} ===== {title} ====="


def _doc_block_start_line(lines: list[str], symbol_idx: int, rule: _LangRule) -> int:
    """从符号行往上回溯到文档注释块首行（0 基），分节注释要插在整块注释之前。"""
    start = symbol_idx
    i = symbol_idx - 1
    block_end = rule.block_comment[1] if rule.block_comment else "*/"
    block_start = rule.block_comment[0] if rule.block_comment else "/*"
    scanning = True
    while scanning and i >= 0:
        current = lines[i].strip()
        if _RE_SECTION_GENERIC.match(current):
            scanning = False
        elif current.endswith(block_end) or current.endswith("-->"):
            opener = "<!--" if current.endswith("-->") else block_start
            j = i
            while j >= 0 and opener not in lines[j].strip():
                j -= 1
            if j >= 0:
                start = j
                i = j - 1
            else:
                scanning = False
        elif rule.line_comment and current.startswith(rule.line_comment):
            start = i
            i -= 1
        else:
            scanning = False
    return start


def plan_section_comments(
    text: str, lang_id: str, plans: Sequence[SectionPlan]
) -> list[SectionEdit]:
    """计算分节注释插入计划：插到分区首个符号的文档注释块之前。

    幂等：符号前（含文档块内）已有分节注释就跳过；标题单行限长；找不到符号的分区跳过。
    """
    language = lang_id if lang_id in _LANG_RULES else "plaintext"
    rule = _LANG_RULES[language]
    lines = text.split("\n")
    outline = outline_for_language(text, language)

    by_name: dict[str, int] = {}
    for sym in outline.symbols:
        by_name.setdefault(sym.name, sym.n)

    edits: list[SectionEdit] = []
    used: set[int] = set()
    for plan in plans:
        raw_title = re.sub(r"[\r\n]+", " ", str(plan.title or ""))
        title = re.sub(r"\s+", " ", raw_title).strip()[:_SECTION_TITLE_MAX]
        if not title:
            continue
        symbol_line = 0
        if plan.start_name and plan.start_name in by_name:
            symbol_line = by_name[plan.start_name]
        if not symbol_line:
            for name in plan.symbol_names or []:
                n = by_name.get(name)
                if n and (not symbol_line or n < symbol_line):
                    symbol_line = n
        if not symbol_line:
            continue
        symbol_idx = symbol_line - 1
        insert_idx = _doc_block_start_line(lines, symbol_idx, rule)
        insert_line = insert_idx + 1
        if insert_line in used:
            continue
        already = any(
            _RE_SECTION_GENERIC.match(lines[k]) is not None
            for k in range(max(0, insert_idx - 1), symbol_idx + 1)
        )
        if already:
            continue
        used.add(insert_line)
        edits.append(SectionEdit(line=insert_line, text=format_section_line(rule, title)))
    edits.sort(key=lambda item: item.line)
    return edits


def apply_section_edits(text: str, edits: Sequence[SectionEdit]) -> str:
    """把插入编辑应用到文本，返回新文本（行号越界抛 ValueError）。"""
    lines = text.split("\n")
    at: dict[int, list[str]] = {}
    for edit in edits:
        if edit.line < 1 or edit.line > len(lines):
            raise ValueError(f"分节注释插入行号越界：{edit.line}（文件共 {len(lines)} 行）")
        at.setdefault(edit.line, []).append(edit.text)
    out: list[str] = []
    for index in range(1, len(lines) + 1):
        out.extend(at.get(index, ()))
        out.append(lines[index - 1])
    return "\n".join(out)


# ————————————————————————— 工具参数 —————————————————————————


class SectionPlan(BaseModel):
    title: str = Field(description="分区标题（单行；插入分节注释用，超过 120 字符会截断）")
    start_name: str | None = Field(
        default=None, description="该分区首个符号的准确名字（优先于 symbol_names）"
    )
    symbol_names: list[str] | None = Field(
        default=None,
        description="候选符号名列表；取在源码中出现最早的那个符号来定位该分区",
    )


class CodeOutlineArgs(BaseModel):
    path: str = Field(description="相对工作区根目录的源码文件路径")
    action: Literal["read", "maintain"] = Field(
        default="read",
        description=("read（默认）只输出大纲；maintain 按 sections 把分节注释写进源码后再输出大纲"),
    )
    language: str | None = Field(
        default=None,
        description=(
            "强制指定语言（python/javascript/typescript/go/rust/java/c/cpp/csharp/"
            "ruby/php/swift/kotlin/sql/shell/markdown/html/xml/yaml/plaintext）；"
            "不填按扩展名识别"
        ),
    )
    sections_only: bool = Field(default=False, description="只输出分节导航，不列符号索引")
    offset: int = Field(
        default=0, ge=0, description="符号索引起始偏移（0 基）；续取时填上次返回的条数"
    )
    limit: int = Field(
        default=DEFAULT_OUTLINE_LIMIT,
        ge=1,
        le=MAX_OUTLINE_LIMIT,
        description=f"符号索引本次最多返回多少条（默认 {DEFAULT_OUTLINE_LIMIT}，上限 {MAX_OUTLINE_LIMIT}）",
    )
    section: str | None = Field(
        default=None, description="按分节标题子串过滤符号索引（只看落在该分节行区间内的符号）"
    )
    sections: list[SectionPlan] | None = Field(
        default=None,
        description=(
            f"仅 action=maintain 使用：语义分区列表（建议 5~10 个，最多 {MAX_OUTLINE_SECTIONS} 个），"
            "每项含 title 与 start_name / symbol_names"
        ),
    )


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.0f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.0f} KB"
    return f"{num_bytes} B"


def _outline_danger(arguments: Mapping[str, JsonValue]) -> DangerLevel:
    """按参数细化危险等级：maintain 是写文件（WRITE），其余按 READ。

    `danger_when` 收到的是 raw 参数 dict（默认值未物化），缺省 action 按 read。
    """
    return DangerLevel.WRITE if arguments.get("action") == "maintain" else DangerLevel.READ


def _outline_parallel(arguments: Mapping[str, JsonValue]) -> bool:
    """只读参数组合可与同批其它只读工具并行；maintain 写文件保持串行。"""
    return arguments.get("action", "read") != "maintain"


def _looks_like_non_utf8_text(head: bytes) -> bool:
    """未识别出二进制签名、且头部没有控制字节：按「可能是 GBK 等非 UTF-8 文本」处理。

    ``sniff_bytes`` 只把严格合法 UTF-8 判为 text，GBK 源码会被归为「无法识别的二进制文件」；
    源码里的中文注释在 GBK 下没有 NUL/控制字节，可据此与真正的二进制区分开。
    """
    return not any(byte < 0x09 or 0x0E <= byte < 0x20 or byte == 0x7F for byte in head)


async def _load_source(target: Path, requested: str) -> tuple[bytes, bytes, bool]:
    """读头部与最多 `MAX_OUTLINE_BYTES + 1` 字节；OS 错误统一包成 `ExecError`。"""

    def _read() -> bytes:
        # Windows 上 open(目录) 抛 PermissionError 而不是 IsADirectoryError，先显式判定。
        if target.is_dir():
            raise IsADirectoryError(target)
        with target.open("rb") as fh:
            return fh.read(MAX_OUTLINE_BYTES + 1)

    try:
        raw = await asyncio.to_thread(_read)
    except FileNotFoundError:
        raise ExecError(
            f"file not found: {requested}",
            code=ErrorCode.EXEC_FAILED,
            details={"path": requested},
        ) from None
    except IsADirectoryError:
        raise ExecError(
            f"is a directory: {requested}",
            code=ErrorCode.EXEC_FAILED,
            details={"path": requested},
        ) from None
    except OSError as exc:
        raise ExecError(
            f"cannot read {requested}: {type(exc).__name__}: {exc}",
            code=ErrorCode.EXEC_FAILED,
            details={"path": requested},
        ) from exc
    truncated = len(raw) > MAX_OUTLINE_BYTES
    if truncated:
        raw = raw[:MAX_OUTLINE_BYTES]
    return raw[:PROBE_BYTES], raw, truncated


def build_code_outline_tools(execution: LocalExecution) -> list[ToolDefinition]:
    """构建 `code_outline`（与文件/媒体工具共用同一个 `LocalExecution` 路径监狱）。"""

    async def code_outline(ctx: ToolContext, args: CodeOutlineArgs) -> ToolOutcome:
        target = execution.workspace.resolve(args.path)
        head, raw, truncated = await _load_source(target, args.path)
        display = execution.workspace.display(target)

        info = sniff_bytes(head, ext=target.suffix)
        unknown_bytes = info.kind == "archive" and info.label == "无法识别的二进制文件"
        non_utf8_text = unknown_bytes and _looks_like_non_utf8_text(head)
        if info.kind != "text" and not non_utf8_text:
            return ToolOutcome(
                content=(
                    f"{display} 是{info.label}，不是文本源码；code_outline 只解析纯文本。"
                    "图片请用 read_image，视频请用 read_video，文档/表格走对应的读取工具。"
                ),
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )

        lang_id, label = detect_language(args.path)
        if args.language is not None and args.language.strip():
            requested = args.language.strip().lower()
            lang_id = _LANG_ALIASES.get(requested, requested)
            if lang_id not in _LANG_RULES:
                options = ", ".join(sorted(_LANG_RULES))
                return ToolOutcome(
                    content=f"未知语言：{args.language}。可选：{options}",
                    is_error=True,
                    code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
                )
            label = _LANG_RULES[lang_id].label

        if args.action == "maintain":
            return await _maintain(execution, args, lang_id, label, display, raw, truncated)

        text = raw.decode("utf-8", errors="replace")
        outline = outline_for_language(text, lang_id)
        rendered, returned, scoped = _render_outline(
            display,
            outline,
            sections_only=args.sections_only,
            offset=args.offset,
            limit=args.limit,
            section=args.section,
        )
        notes: list[str] = []
        if non_utf8_text:
            notes.append(
                "文件不是合法 UTF-8 文本（可能是 GBK 等编码），已按替换字符解码；"
                "中文注释若显示为乱码，请先转码为 UTF-8"
            )
        if truncated:
            notes.append(
                f"文件超过 {_format_size(MAX_OUTLINE_BYTES)}，只解析了开头部分"
                "（行号仍从文件头起算）；后段可用 grep 定位或分段处理"
            )
        suffix = ("\n\n（" + "；".join(notes) + "）") if notes else ""
        content = (
            rendered + f"\n\n（语言：{label}。大纲仅供定位；要某段正文请用 read_file "
            "指定 offset（起始行）/limit（行数）。）" + suffix
        )
        value: dict[str, JsonValue] = {
            "path": display,
            "action": "read",
            "language": lang_id,
            "language_label": label,
            "lines": outline.lines,
            "sections_count": len(outline.sections),
            "symbols_count": len(outline.symbols),
            "returned": returned,
            "scoped_count": scoped,
            "offset": args.offset,
            "limit": args.limit,
            "truncated": truncated,
        }
        return ToolOutcome(content=content, value=value)

    return [
        ToolDefinition(
            name="code_outline",
            priority=8,
            category="search_files",
            # 按需发现：与 glob / grep 同组，由 tool_search 索引、tool_load 加载。
            always_visible=False,
            description=(
                "查看源码大纲：按语言规则提取分节导航与函数/类/箭头函数/case 符号（带行号），"
                "用于在大文件中先定位再 read_file，不必整篇通读。"
                "支持 Python/JavaScript/TypeScript/Go/Rust/Java/C/C++/C#/Swift/Kotlin/"
                "Ruby/PHP/SQL/Shell/Markdown/HTML/XML/YAML（未知扩展名按纯文本做通用分节/函数猜测），"
                "二进制文件不支持。read（默认）是只读，可用 sections_only / section / offset / limit "
                "分页过滤；maintain 按 sections 把 `// ===== 标题 =====` 风格的分节注释插入源码"
                "（幂等：已有分节注释的符号跳过；只写合法 UTF-8，保留换行符与 BOM；作为写操作需确认）。"
            ),
            args_model=CodeOutlineArgs,
            handler=code_outline,
            danger=DangerLevel.READ,
            target_args=("path",),
            # 整体非并发安全：read 由 parallel_when 按参数放行，maintain 写文件保持串行。
            concurrency_safe=False,
            parallel_when=_outline_parallel,
            danger_when=_outline_danger,
            # 本身有 offset/limit 分页，和 read_file 一样不落 spill 盘。
            spillable=False,
            result_policy=ResultPolicy.TEXT,
        )
    ]


async def _maintain(
    execution: LocalExecution,
    args: CodeOutlineArgs,
    lang_id: str,
    label: str,
    display: str,
    raw: bytes,
    truncated: bool,
) -> ToolOutcome:
    """`action="maintain"`：插入分节注释并写回（保换行符/BOM，只写合法 UTF-8）。"""
    if truncated:
        return ToolOutcome(
            content=(
                f"文件超过 {_format_size(MAX_OUTLINE_BYTES)}，maintain 不改写"
                "（只解析了开头，写回会截掉后半段）。请用 edit_file 局部修改，"
                "或用 action=read 查看开头大纲。"
            ),
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    bom = raw.startswith(b"\xef\xbb\xbf")
    try:
        text = raw.decode("utf-8-sig" if bom else "utf-8")
    except UnicodeDecodeError:
        return ToolOutcome(
            content=(
                f"{display} 不是合法 UTF-8 文本，maintain 不写回（避免破坏原编码）；"
                "action=read 仍可只读大纲。"
            ),
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    normalized = text.replace("\r\n", "\n")
    eol = "\r\n" if "\r\n" in text else "\n"

    sections = args.sections or []
    if not sections:
        return ToolOutcome(
            content=(
                "maintain 需要提供 sections（5~10 个语义分区，每项含 title 与 "
                "start_name / symbol_names）；先用 action=read 查看准确符号名。"
            ),
            is_error=True,
            code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
        )
    if len(sections) > MAX_OUTLINE_SECTIONS:
        return ToolOutcome(
            content=(
                f"sections 过多（上限 {MAX_OUTLINE_SECTIONS} 个分区）：收到 {len(sections)} 个。"
            ),
            is_error=True,
            code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
        )

    edits = plan_section_comments(normalized, lang_id, sections)
    if not edits:
        return ToolOutcome(
            content=(
                "没有可写入的分节：符号名未匹配到任何函数/类，或这些符号前已有分节注释。"
                "先用 action=read 拿准确符号名再试。"
            ),
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )
    updated = apply_section_edits(normalized, edits)
    if updated == normalized:
        return ToolOutcome(
            content=f"文件内容未变化：{display}",
            is_error=True,
            code=str(ErrorCode.TOOL_FAILED),
        )

    to_write = updated.replace("\n", eol) if eol != "\n" else updated
    if bom:
        to_write = "\ufeff" + to_write
    await execution.write_text(args.path, to_write)

    lines_before = len(normalized.split("\n"))
    lines_after = len(updated.split("\n"))
    outline_after = outline_for_language(updated, lang_id)
    rendered, returned, scoped = _render_outline(
        display,
        outline_after,
        sections_only=args.sections_only,
        offset=args.offset,
        limit=args.limit,
        section=args.section,
    )
    inserted_text = "、".join(str(edit.line) for edit in edits)
    content = (
        f"已在 {display} 插入 {len(edits)} 处分节注释（第 {inserted_text} 行；语言：{label}），"
        f"行数 {lines_before} → {lines_after}。\n\n{rendered}\n\n"
        "（大纲仅供定位；要某段正文请用 read_file 指定 offset（起始行）/limit（行数）。）"
    )
    inserted_lines: list[JsonValue] = [edit.line for edit in edits]
    value: dict[str, JsonValue] = {
        "path": display,
        "action": "maintain",
        "language": lang_id,
        "language_label": label,
        "inserted": len(edits),
        "inserted_lines": inserted_lines,
        "lines_before": lines_before,
        "lines_after": lines_after,
        "lines": outline_after.lines,
        "sections_count": len(outline_after.sections),
        "symbols_count": len(outline_after.symbols),
        "returned": returned,
        "scoped_count": scoped,
        "offset": args.offset,
        "limit": args.limit,
        "truncated": False,
    }
    return ToolOutcome(content=content, value=value)


__all__ = [
    "DEFAULT_OUTLINE_LIMIT",
    "MAX_OUTLINE_BYTES",
    "MAX_OUTLINE_LIMIT",
    "MAX_OUTLINE_SECTIONS",
    "CodeOutline",
    "CodeOutlineArgs",
    "OutlineSection",
    "OutlineSymbol",
    "SectionEdit",
    "SectionPlan",
    "apply_section_edits",
    "build_code_outline_tools",
    "detect_language",
    "format_outline_text",
    "format_section_line",
    "outline_for_language",
    "plan_section_comments",
]
