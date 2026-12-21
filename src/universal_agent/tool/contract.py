"""内联图表的渲染契约。

抄 WorkBuddy Visualizer 的思路：**图不是模型自由画出来的，是有 design contract 的**。
差别在落到我们这边时加了一道服务端校验——前端拿到的 markup 可能来自工具，也可能
来自将来的扩展工具，不能假设它一定是安全的。

契约要点：

- 只允许 `<svg>`，必须有 `viewBox`，宽度固定 680（与前端容器一致）；
- 颜色用**前端的语义 CSS 变量**（`--accent` / `--text` / `--text-muted` / `--border`
  等），不写 hex——主题切换后仍然可读；
- 禁止 script / foreignObject / iframe / 事件属性 / `javascript:` / `url(...)`；
- 模型永远看不到也不产出 markup 源码：工具只收结构化数据，服务端套模板生成。
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser

VIEWBOX_WIDTH = 680

# 前端 styles.css 里已有的变量。写在这里是为了让服务端模板不会发明新颜色名。
COLORS = {
    "accent": "var(--accent)",
    "text": "var(--text)",
    "muted": "var(--text-muted)",
    "border": "var(--border)",
    "surface": "var(--bg-subtle)",
    "success": "var(--success)",
    "warning": "var(--warning)",
    "danger": "var(--danger)",
}
SERIES = tuple(f"var(--chart-{i})" for i in range(1, 7))

_FORBIDDEN_TAGS = frozenset(
    {
        "script",
        "foreignobject",
        "iframe",
        "object",
        "embed",
        "style",
        "link",
        "meta",
        "base",
        "form",
        "input",
        "a",
        "img",
        "video",
        "audio",
    }
)
_HEX = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_BAD_VALUE = re.compile(r"javascript:|data:|expression\(|url\(", re.IGNORECASE)


class WidgetError(ValueError):
    """markup 不满足契约。调用方应把它变成工具的明确失败，而不是把内容发出去。"""


class _Inspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.problems: list[str] = []
        self.tags: list[str] = []
        self.has_viewbox = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        self.tags.append(lower)
        if lower in _FORBIDDEN_TAGS:
            self.problems.append(f"禁止的标签：<{tag}>")
        for key, value in attrs:
            name = key.lower()
            if name.startswith("on"):
                self.problems.append(f"禁止的事件属性：{key}")
            if name in {"href", "xlink:href", "src", "action"} or name.startswith("xmlns:"):
                # 模板里不需要任何外链；xmlns:xlink 也不必要。
                if name.startswith("xmlns:"):
                    continue
                self.problems.append(f"禁止的外链属性：{key}")
            if name == "viewbox":
                self.has_viewbox = True
            if value is None:
                continue
            if _BAD_VALUE.search(value):
                self.problems.append(f"属性 {key} 含被禁止的内容")
            if _HEX.search(value):
                self.problems.append(f"属性 {key} 含硬编码颜色，请用语义变量")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    # 实体引用（&amp; / &lt;）允许：它们只是文本，且 html.escape 生成的就是这些。
    # 危险标签由 handle_starttag 拦，不需要在这里连合法转义一起禁掉。


def validate(markup: str) -> str:
    """检查并返回原 markup；不合格抛 `WidgetError`。"""
    if not markup.lstrip().lower().startswith("<svg"):
        raise WidgetError("图表必须从一个 <svg> 标签开始")
    inspector = _Inspector()
    try:
        inspector.feed(markup)
        inspector.close()
    except Exception as exc:  # HTMLParser 对极端畸形输入仍可能抛
        raise WidgetError(f"markup 解析失败：{exc}") from exc
    if not inspector.has_viewbox:
        raise WidgetError("<svg> 必须有 viewBox")
    if not inspector.tags:
        raise WidgetError("空的图表")
    if inspector.problems:
        raise WidgetError("；".join(dict.fromkeys(inspector.problems))[:500])
    return markup


def svg_doc(*, title: str, height: int, body: str) -> str:
    """造一个合规的 SVG 外壳。工具只负责填 body，不碰颜色与属性细节。"""
    safe_title = html.escape(title or "图表")
    markup = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="100%" '
        f'viewBox="0 0 {VIEWBOX_WIDTH} {height}" role="img">'
        f"<title>{safe_title}</title>{body}</svg>"
    )
    return validate(markup)
