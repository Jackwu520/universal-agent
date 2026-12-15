"""HTML → 正文。

默认用 stdlib `HTMLParser`，零依赖：这个是通用 Agent 的只读抓取，不该为了它
把一份采集领域的重依赖变成必装项。但 stdlib 的正文准确率一般，所以装了
`trafilatura`（`pip install -e '.[web]'`）就自动改用它——两条路径返回同一个形状，
调用方不需要知道走了哪条。

不做的事：执行 JS、保留链接地址、保留图片。W0 只要"这一页说了什么"，
给模型一段干净文本比给它半结构化的 HTML 更省 token。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser

_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

# 这些标签里的内容不是正文。脚本和样式必须去掉——它们经常比正文还长。
_SKIP = frozenset(
    {
        "script",
        "style",
        "noscript",
        "svg",
        "template",
        "iframe",
        "form",
        "nav",
        "header",
        "footer",
        "aside",
        "select",
        "button",
    }
)
# 这些标签之间应该换行，否则 `<p>甲</p><p>乙</p>` 会粘成"甲乙"。
_BLOCK = frozenset(
    {
        "p",
        "div",
        "br",
        "li",
        "tr",
        "td",
        "th",
        "section",
        "article",
        "main",
        "blockquote",
        "pre",
        "hr",
        "table",
        "ul",
        "ol",
        "dl",
        "dd",
        "dt",
    }
    | {f"h{i}" for i in range(1, 7)}
)


@dataclass(slots=True)
class Extracted:
    title: str
    text: str


class _TextCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP:
            self._skip_depth += 1
        elif self._skip_depth == 0 and tag in _BLOCK:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip_depth == 0 and tag in _BLOCK:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif self._skip_depth == 0 and tag in _BLOCK:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        lines = [line.strip() for line in "".join(self._parts).splitlines()]
        return "\n".join(line for line in lines if line)


def _normalize_title(raw: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", "", raw).split())


def extract(html: str, *, max_chars: int) -> Extracted:
    """返回标题与正文，正文最多 `max_chars` 字符（截断在调用方也会再做一次）。"""
    title_match = _TITLE.search(html)
    title = _normalize_title(title_match.group(1)) if title_match else ""

    try:
        import trafilatura  # type: ignore[import-not-found]
    except ImportError:
        pass
    else:
        rich = trafilatura.extract(html, include_comments=False, include_tables=True)
        if rich and rich.strip():
            return Extracted(title=title, text=rich.strip()[:max_chars])

    collector = _TextCollector()
    try:
        collector.feed(html)
        collector.close()
    except Exception:
        # HTMLParser 对畸形 HTML 很宽容，但真遇到解析异常也不能把整次抓取变成失败：
        # 返回空正文，由工具层报 MISMATCH（"拿到了 HTML 但提不出正文"）。
        return Extracted(title=title, text="")
    return Extracted(title=title, text=collector.text()[:max_chars])
