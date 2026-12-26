"""`uiautomator dump` 的 XML → `list[UiNode]`。

**为什么单独拆一个文件**：这是整个 Mobile World 里唯一能纯函数测试的部分。
用一个样本 XML 就能覆盖空 dump、被截断的 dump、缺 bounds、超长文本、密码框、
几百个纯布局节点等畸形输入——不需要真机，也不需要 adb。
适配器（`adb.py`）只负责拿到字符串，把"字符串变成结构"这件事全部压在这里。

解析策略是**过滤而不是截断**：先扔掉对"屏幕上有什么"毫无贡献的布局容器，
再对剩下的做数量上限。反过来做（先截前 N 个）会得到一屏 `FrameLayout`，
模型看完仍然不知道屏幕上有什么——那比不返回更糟。
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from universal_agent.kernel.text import clip_text
from universal_agent.tool.types import ActionStatus
from universal_agent.world.mobile.resources.model import (
    MobileError,
    UiDump,
    UiNode,
)

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")

# 没有文字但本身可交互的控件类型。剩下的 ImageView/FrameLayout/View 之类
# 只有在 clickable / scrollable 为真时才保留——否则一屏能刷出几百个空节点。
_INTERACTIVE_CLASSES = frozenset(
    {
        "EditText",
        "Button",
        "ImageButton",
        "CheckBox",
        "Switch",
        "SwitchCompat",
        "RadioButton",
        "SeekBar",
        "Spinner",
        "AutoCompleteTextView",
        "TextInputEditText",
    }
)

_PASSWORD_MASK = "••••••"


def parse_ui_dump(
    xml: str,
    *,
    max_nodes: int = 60,
    max_text: int = 120,
) -> UiDump:
    """把一份 uiautomator XML 解析成结构化节点列表。

    失败（空内容 / 非法 XML）**抛错而不是返回空列表**：空列表的语义是
    "这一屏确实什么都没有"，而解析失败的语义是"我不知道这一屏有什么"。
    把后者伪装成前者，模型会笃定地告诉用户"屏幕上没有内容"。
    """
    if not xml or not xml.strip():
        raise MobileError(
            ActionStatus.FAILED,
            "UI dump 为空：uiautomator 没有输出内容（可能是界面正在切换或无障碍服务未就绪）",
        )

    text = xml.strip()
    # uiautomator 有时会在 XML 前打印 "UI hierchary dumped to: ..."（官方拼写就是错的）。
    # 从第一个 '<' 开始截，比按行猜更稳。
    start = text.find("<")
    if start > 0:
        text = text[start:]

    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise MobileError(
            ActionStatus.FAILED,
            f"UI dump 不是合法 XML（{exc}）。常见原因：dump 被截断、界面正在动画",
        ) from exc

    rotation = parse_int_or_none(root.get("rotation"))
    width: int | None = None
    height: int | None = None

    all_nodes = list(root.iter("node"))
    root_bounds = _bounds(root.get("bounds"))
    if root_bounds is not None:
        width, height = root_bounds[2], root_bounds[3]
    elif all_nodes:
        # 有的 ROM 根节点没有 bounds，退而取第一个子节点的右下角。
        first = _bounds(all_nodes[0].get("bounds"))
        if first is not None:
            width, height = first[2], first[3]

    kept: list[UiNode] = []
    seen: set[tuple[str, str, tuple[int, int, int, int] | None]] = set()
    truncated = False

    for element in all_nodes:
        node = _to_node(element, index=len(kept), max_text=max_text)
        if node is None:
            continue
        if not _is_worth_keeping(element, node):
            continue
        # 同一段文字常常被父子两层各报一次（可点的父容器 + 纯文本的子 View）。
        # 不去重的话模型会把一个按钮看成两个，后续动作也容易点错层。
        key = (node.text, node.desc, node.bounds)
        if key in seen:
            continue
        seen.add(key)
        if len(kept) >= max_nodes:
            truncated = True
            break
        kept.append(node)

    return UiDump(
        nodes=kept,
        total_nodes=len(all_nodes),
        truncated=truncated,
        width=width,
        height=height,
        rotation=rotation,
    )


def _to_node(element: ET.Element, *, index: int, max_text: int) -> UiNode | None:
    clickable = _bool(element.get("clickable"))
    scrollable = _bool(element.get("scrollable"))
    password = _bool(element.get("password"))

    raw_text = element.get("text") or ""
    desc = element.get("content-desc") or ""
    if password and raw_text:
        # 密码框里的字符可能被 uiautomator 原样读出，也可能是一串圆点。
        # 两种情况都不该进模型上下文：这是用户输入的秘密，不是界面内容。
        raw_text = _PASSWORD_MASK

    return UiNode(
        index=index,
        text=_clip(raw_text, max_text),
        desc=_clip(desc, max_text),
        resource_id=element.get("resource-id") or "",
        class_name=element.get("class") or "",
        clickable=clickable,
        scrollable=scrollable,
        enabled=_bool(element.get("enabled"), default=True),
        # 状态三件套必须解析：`_is_worth_keeping` 保留的节点里，有一整类是
        # "只有状态没有文字"的（匿名 Switch、时间盘当前行），不读它们等于没保留。
        selected=_bool(element.get("selected")),
        checked=_bool(element.get("checked")),
        focused=_bool(element.get("focused")),
        password=password,
        bounds=_bounds(element.get("bounds")),
    )


def _is_worth_keeping(element: ET.Element, node: UiNode) -> bool:
    if node.text or node.desc:
        return True
    if node.clickable or node.scrollable:
        return True
    # 状态本身也是信息：一个没有文字、不可点的节点，如果它是勾选的，
    # 那它多半是开关的视觉部分（真机上 Switch 的文字在兄弟节点里）。
    if node.checked or node.selected or node.focused:
        return True
    short = node.class_name.rsplit(".", 1)[-1]
    return short in _INTERACTIVE_CLASSES


def _bounds(raw: str | None) -> tuple[int, int, int, int] | None:
    if not raw:
        return None
    match = _BOUNDS_RE.search(raw)
    if match is None:
        return None
    x1, y1, x2, y2 = (int(group) for group in match.groups())
    if x2 < x1 or y2 < y1:
        return None
    return (x1, y1, x2, y2)


def _bool(raw: str | None, *, default: bool = False) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() == "true"


def parse_int_or_none(raw: str | None, *, strip: bool = False) -> int | None:
    """把字符串解析为整数；`None`、空白与非法值一律返回 `None`。

    `strip=True` 兼容 adb 的 `int(raw.strip())` 口径；默认保留 dump 原口径。
    """
    if raw is None:
        return None
    try:
        return int(raw.strip() if strip else raw)
    except (ValueError, AttributeError):
        return None


def _clip(text: str, limit: int) -> str:
    return clip_text(text, limit)


__all__ = ["parse_int_or_none", "parse_ui_dump"]
