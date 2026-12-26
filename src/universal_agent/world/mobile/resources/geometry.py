"""UI 节点几何判定：覆盖点的最小面积节点。"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from universal_agent.world.mobile.resources.model import UiNode


def smallest_covering(
    nodes: Sequence[UiNode],
    x: int,
    y: int,
    predicate: Callable[[UiNode], bool],
) -> UiNode | None:
    """返回满足 `predicate` 且包围盒覆盖 `(x, y)` 的面积最小节点；并列取先出现者。"""
    best: UiNode | None = None
    best_area: int | None = None
    for node in nodes:
        if not predicate(node) or node.bounds is None:
            continue
        x1, y1, x2, y2 = node.bounds
        if not (x1 <= x <= x2 and y1 <= y <= y2):
            continue
        area = max(0, x2 - x1) * max(0, y2 - y1)
        if best_area is None or area < best_area:
            best, best_area = node, area
    return best


__all__ = ["smallest_covering"]
