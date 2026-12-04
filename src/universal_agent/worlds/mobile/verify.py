"""动作验证：把"点了之后屏幕到底变没变"翻译成 `ActionStatus` + 证据。

**为什么单独一个纯函数文件**：这是 M1 里唯一能被穷举测试的部分。
`dump.py` 负责"屏幕是什么"，这里负责"这次操作算不算成功"，
两者都不碰 adb，所以「点到空白 / 点到可点控件 / 前台变化 / 节点变化 / 已在桌面」
这些组合可以不用真机全部覆盖。真机只负责证明链路通，不负责证明每条分支对。

三条判据的来源：

- `foreground`：前台组件变了，说明**页面切换**了；
- `fingerprint`：节点集合变了，说明**同一页内容变了**（弹窗、勾选、列表刷新）；
- `hit`：点击位置落在哪个可点控件上（用**动作前**的快照算，动作后那个控件可能已经没了）。

判定原则（与 M0 的"退出码不等于正常"同源）：**没有正向证据就不说成功**。
但"没有证据"和"证据相反"必须分开说——这就是 `Verification` 存在的原因。
"""

from __future__ import annotations

import hashlib

from pydantic import BaseModel

from universal_agent.tools.types import ActionStatus
from universal_agent.worlds.mobile.model import (
    MobileSnapshot,
    UiNode,
    Verification,
)


class Verdict(BaseModel):
    """一次验证的结论。`evidence` 是给人和日志看的依据，`detail` 是给模型看的解释。"""

    status: ActionStatus
    verification: Verification
    evidence: str
    detail: str

    @property
    def ok(self) -> bool:
        return self.status is ActionStatus.SUCCEEDED


def foreground_of(snapshot: MobileSnapshot) -> str | None:
    return snapshot.foreground.component if snapshot.foreground is not None else None


def package_of(snapshot: MobileSnapshot) -> str | None:
    return snapshot.foreground.package if snapshot.foreground is not None else None


def node_fingerprint(snapshot: MobileSnapshot) -> str:
    """节点集合的稳定指纹。

    只取"人能看见或能点"的四个属性，**不含 index**：index 是过滤后的序号，
    界面多一个节点就会整体后移，用它做指纹会把"完全没变"误判成"变了"。
    """
    items = sorted(
        (node.text, node.desc, node.resource_id, node.class_name, node.bounds or (0, 0, 0, 0))
        for node in snapshot.nodes
    )
    digest = hashlib.sha1(repr(items).encode("utf-8")).hexdigest()
    return digest[:16]


def hit_test(nodes: list[UiNode], x: int, y: int) -> UiNode | None:
    """点 (x, y) 落在哪个**可交互**节点上。

    取面积最小的那个：uiautomator 会把一个列表项和它内部的按钮都报成 clickable，
    取最外层会得到"点在了整个 RecyclerView 上"这种没用的结论。
    """
    best: UiNode | None = None
    best_area: int | None = None
    for node in nodes:
        if not node.clickable or not node.enabled or node.bounds is None:
            continue
        x1, y1, x2, y2 = node.bounds
        if not (x1 <= x <= x2 and y1 <= y <= y2):
            continue
        area = max(0, x2 - x1) * max(0, y2 - y1)
        if best_area is None or area < best_area:
            best, best_area = node, area
    return best


def _changed(before: MobileSnapshot, after: MobileSnapshot) -> tuple[bool, bool]:
    """返回 (前台变了, 节点变了)。两个都算"界面发生了变化"。"""
    return (
        foreground_of(before) != foreground_of(after),
        node_fingerprint(before) != node_fingerprint(after),
    )


def verify_tap(before: MobileSnapshot, after: MobileSnapshot, x: int, y: int) -> Verdict:
    """点击的判定。**不能只看"界面变了没有"**——要看这一点上本来有什么。"""
    fg_changed, nodes_changed = _changed(before, after)
    changed = fg_changed or nodes_changed
    hit = hit_test(before.nodes, x, y)

    if hit is not None and changed:
        what = "前台切换到 " + str(foreground_of(after)) if fg_changed else "页面内容发生变化"
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="confirmed",
            evidence="target_effect",
            detail=f"命中可点控件「{hit.label()}」，{what}",
        )
    if hit is not None:
        # 命中了控件却没有反应：这是**明确的**异常信号，不是"无法判断"。
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="no_effect",
            evidence="target_no_effect",
            detail=(
                f"命中可点控件「{hit.label()}」，但界面没有任何变化"
                "（控件无响应，或变化是瞬时的 Toast/涟漪）。重发同样的点击不会有用"
            ),
        )
    if changed:
        # 点在空白处却变了：变化不能归因于某个控件（可能是列表滚动、画布类区域）。
        # 仍然算成功，但证据只到"界面变化"为止，不假装知道是谁引起的。
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="confirmed",
            evidence="screen_changed_without_target",
            detail="该位置没有可交互控件，但界面确实发生了变化（可能是滚动或画布区域）",
        )
    # 点在空白处且没变化：这是**可验证的预期状态**，不是失败。
    return Verdict(
        status=ActionStatus.SUCCEEDED,
        verification="inert_target",
        evidence="inert_target",
        detail="该位置没有可交互控件，界面未变化与预期一致（点空白本来就是 no-op）",
    )


def verify_home(
    before: MobileSnapshot, after: MobileSnapshot, home_package: str | None
) -> Verdict:
    """回桌面：有**可命名的目标状态**，所以判定比 tap/back 强。

    只认前台切换：同一前台里节点变了（弹窗、列表刷新）不代表"回到了桌面"。
    """
    fg_changed, _ = _changed(before, after)
    after_pkg = package_of(after)
    before_pkg = package_of(before)

    if home_package is not None and after_pkg == home_package:
        # 动作前就在桌面 → "本来就满足"；动作前不在、现在在 → "到达了"。
        # 两者都是成功，但对"这次操作有没有起作用"的回答完全不同。
        if before_pkg == home_package:
            return Verdict(
                status=ActionStatus.SUCCEEDED,
                verification="already_satisfied",
                evidence="already_home",
                detail="动作前就在桌面，界面无变化符合预期",
            )
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="reached",
            evidence="home_reached",
            detail=f"前台已是桌面（{home_package}）",
        )
    if fg_changed:
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="unexpected_screen",
            evidence="unexpected_screen",
            detail=f"按了 home，但前台是 {foreground_of(after)}，不是桌面",
        )
    if home_package is None:
        return Verdict(
            status=ActionStatus.MISMATCH,
            verification="insufficient",
            evidence="insufficient",
            # 关键：说"无法确认"，不说"失败"。命令确实被设备接受了。
            detail=(
                "命令已执行，但**无法确认效果**：界面没有变化，且本机拿不到桌面组件名，"
                "因此判断不了「已经在桌面」还是「home 没生效」。请用 mobile_observe 再看一次"
            ),
        )
    return Verdict(
        status=ActionStatus.MISMATCH,
        verification="insufficient",
        evidence="insufficient",
        detail=(
            "命令已执行，但**无法确认效果**：界面没有变化，而动作前的前台不是桌面。"
            "可能 home 被应用拦截，也可能界面变化在抓取时已经结束"
        ),
    )


def verify_back(
    before: MobileSnapshot, after: MobileSnapshot, home_package: str | None
) -> Verdict:
    """返回：期望"离开当前界面"，但没有一个可命名的目标，所以只能靠变化来判断。"""
    fg_changed, nodes_changed = _changed(before, after)
    before_pkg = package_of(before)

    if fg_changed or nodes_changed:
        where = f"前台切换到 {foreground_of(after)}" if fg_changed else "页面内容发生变化"
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="confirmed",
            evidence="screen_changed",
            detail=f"已离开原界面，{where}",
        )
    if home_package is not None and before_pkg == home_package:
        return Verdict(
            status=ActionStatus.SUCCEEDED,
            verification="already_satisfied",
            evidence="already_home",
            detail="动作前就在桌面，返回本来就是 no-op，界面无变化符合预期",
        )
    return Verdict(
        status=ActionStatus.MISMATCH,
        verification="insufficient",
        evidence="insufficient",
        # 不是"返回失败"：命令被接受了，只是屏幕没给证据。
        detail=(
            "命令已执行，但**无法确认效果**：界面没有变化。可能当前已经是该应用的根界面，"
            "也可能返回被应用吞掉了。请用 mobile_observe 看当前屏幕再决定"
        ),
    )


__all__ = [
    "Verdict",
    "foreground_of",
    "hit_test",
    "node_fingerprint",
    "package_of",
    "verify_back",
    "verify_home",
    "verify_tap",
]
