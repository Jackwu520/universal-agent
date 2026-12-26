"""文本截断共享原语（R10 归并）。

各模块原有的 `_clip` 副本只在「是否 strip / 是否折叠空白」上有差异，
统一由这里的两个函数实现，调用方保留各自默认上限与参数命名。
"""

from __future__ import annotations

_ELLIPSIS = "…"


def clip_text(text: str, limit: int, *, strip: bool = True) -> str:
    """按字符上限截断：超长时保留前 `limit - 1` 字符并以省略号收尾。"""
    if strip:
        text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + _ELLIPSIS


def collapse_ws(text: str) -> str:
    """把连续空白折叠为单空格并去掉首尾空白。"""
    return " ".join(text.split())


def clip_inline(text: str, limit: int) -> str:
    """把空白折叠为单空格后按字符上限截断（用于单行提示/通知文案）。"""
    return clip_text(collapse_ws(text), limit)


def remove_whitespace(text: str) -> str:
    """去掉全部空白字符（含内部空白），用于规范化后的逐字比较。"""
    return "".join((text or "").split())


__all__ = ["clip_inline", "clip_text", "collapse_ws", "remove_whitespace"]
