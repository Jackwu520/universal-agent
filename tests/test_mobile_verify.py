"""写操作判定树的纯函数测试。

这一组守的是 M1 唯一真正难的地方：**"点了之后算不算成功"**。
真机只能证明链路通，证明不了这 12 条分支都对——而线上出问题时，
偏偏是这些分支决定了 Agent 是"再试一次"还是"停下来问人"。

三条判定原则（对应 D1 与任务书的要求）：

1. 没有正向证据不说成功；
2. "证据相反"（命中控件却没反应）与"无法确认"必须**分开说**，用 `verification` 区分；
3. 点空白处的 no-op 是**可验证的预期状态**，不是失败。
"""

from __future__ import annotations

from universal_agent.tools.types import ActionStatus
from universal_agent.worlds.mobile.model import (
    DeviceInfo,
    ForegroundApp,
    MobileSnapshot,
    UiNode,
)
from universal_agent.worlds.mobile.verify import (
    hit_test,
    node_fingerprint,
    verify_back,
    verify_home,
    verify_tap,
)

DEVICE = DeviceInfo(serial="TEST", model="Fake", width=1080, height=2400)
SETTINGS = ForegroundApp(package="com.android.settings", activity=".Settings")
LAUNCHER = ForegroundApp(package="com.huawei.android.launcher", activity=".Home")
OTHER = ForegroundApp(package="com.tencent.mm", activity=".ui.LauncherUI")


def snap(foreground: ForegroundApp | None, *nodes: UiNode) -> MobileSnapshot:
    return MobileSnapshot(
        device=DEVICE, foreground=foreground, nodes=list(nodes), total_nodes=len(nodes)
    )


def button(text: str, bounds: tuple[int, int, int, int], *, clickable: bool = True) -> UiNode:
    return UiNode(index=0, text=text, clickable=clickable, bounds=bounds)


# —— hit_test ——


def test_hit_test_picks_the_innermost_control() -> None:
    """列表项和它内部的按钮都报 clickable，取外层会得到"点在整个列表上"这种结论。"""
    outer = button("整个列表项", (0, 0, 1000, 500))
    inner = button("删除", (800, 400, 950, 480))
    assert hit_test([outer, inner], 870, 440) is inner


def test_hit_test_ignores_non_clickable_and_disabled() -> None:
    text = button("一段文字", (0, 0, 500, 100), clickable=False)
    dead = UiNode(index=1, text="已禁用", clickable=True, enabled=False, bounds=(0, 0, 500, 100))
    assert hit_test([text, dead], 100, 50) is None


def test_hit_test_outside_every_bounds() -> None:
    assert hit_test([button("设置", (0, 0, 100, 100))], 500, 500) is None


# —— 指纹 ——


def test_fingerprint_ignores_index_but_tracks_content() -> None:
    a = UiNode(index=0, text="设置", bounds=(0, 0, 10, 10))
    b = UiNode(index=7, text="设置", bounds=(0, 0, 10, 10))
    assert node_fingerprint(snap(LAUNCHER, a)) == node_fingerprint(snap(LAUNCHER, b))

    c = UiNode(index=0, text="相册", bounds=(0, 0, 10, 10))
    assert node_fingerprint(snap(LAUNCHER, a)) != node_fingerprint(snap(LAUNCHER, c))


# —— tap ——

ICON = button("设置", (60, 400, 300, 640))


def test_tap_on_control_with_foreground_change_is_confirmed() -> None:
    verdict = verify_tap(snap(LAUNCHER, ICON), snap(SETTINGS, *[ICON]), 180, 520)

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "confirmed"
    assert verdict.evidence == "target_effect"
    assert "设置" in verdict.detail


def test_tap_on_control_with_content_change_is_confirmed() -> None:
    after = snap(LAUNCHER, ICON, button("已选中", (60, 700, 300, 800)))
    verdict = verify_tap(snap(LAUNCHER, ICON), after, 180, 520)

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "confirmed"
    assert "页面内容" in verdict.detail


def test_tap_on_control_without_any_change_is_mismatch() -> None:
    """命中可点控件却没反应，是**明确的**异常信号，不是"无法判断"。"""
    verdict = verify_tap(snap(LAUNCHER, ICON), snap(LAUNCHER, ICON), 180, 520)

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "no_effect"
    assert "没有任何变化" in verdict.detail
    assert "不会有用" in verdict.detail


def test_tap_on_blank_area_is_a_legitimate_noop() -> None:
    """点空白处没变化是**可验证的预期状态**：那里本来就没有可点的东西。"""
    verdict = verify_tap(snap(LAUNCHER, ICON), snap(LAUNCHER, ICON), 1000, 2000)

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "inert_target"
    assert "没有可交互控件" in verdict.detail


def test_tap_on_blank_area_that_still_changes_screen_is_not_attributed_to_a_control() -> None:
    after = snap(LAUNCHER, button("刷出新内容", (0, 2000, 1080, 2300)))
    verdict = verify_tap(snap(LAUNCHER, ICON), after, 1000, 2000)

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "confirmed"
    assert verdict.evidence == "screen_changed_without_target"


# —— home ——


def test_home_reached() -> None:
    verdict = verify_home(snap(SETTINGS), snap(LAUNCHER), "com.huawei.android.launcher")
    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "reached"


def test_home_already_there() -> None:
    """已经处于目标状态，与"成功到达"必须分开表达。"""
    verdict = verify_home(snap(LAUNCHER), snap(LAUNCHER), "com.huawei.android.launcher")
    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "already_satisfied"


def test_home_went_somewhere_else() -> None:
    verdict = verify_home(snap(SETTINGS), snap(OTHER), "com.huawei.android.launcher")
    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "unexpected_screen"
    assert "不是桌面" in verdict.detail


def test_home_without_launcher_name_says_it_cannot_verify() -> None:
    """拿不到桌面组件时，**说"无法确认"，不说"失败"**（命令确实被设备接受了）。"""
    verdict = verify_home(snap(SETTINGS), snap(SETTINGS), None)
    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient"
    assert "无法确认" in verdict.detail
    assert "失败" not in verdict.detail


# —— back ——


def test_back_with_screen_change_is_confirmed() -> None:
    verdict = verify_back(snap(SETTINGS), snap(LAUNCHER), "com.huawei.android.launcher")
    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "confirmed"


def test_back_on_launcher_is_already_satisfied() -> None:
    verdict = verify_back(snap(LAUNCHER), snap(LAUNCHER), "com.huawei.android.launcher")
    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "already_satisfied"


def test_back_without_change_is_insufficient_not_failed() -> None:
    verdict = verify_back(snap(SETTINGS), snap(SETTINGS), "com.huawei.android.launcher")
    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient"
    assert "无法确认" in verdict.detail
    assert "失败" not in verdict.detail
