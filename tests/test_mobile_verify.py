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
    content_shift,
    hit_test,
    node_fingerprint,
    verify_back,
    verify_home,
    verify_swipe,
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


# —— swipe：内容位移才是滚动的证据 ——
#
# 这一组守的是 M1 第二阶段最容易搞错的两件事：
# 1. "界面变了" ≠ "滚动了"（通知栏、Toast、页面刷新都会变）；
# 2. "测不出" ≠ "没动"（图片网格里根本没有可比较的节点）。

SCROLL_FG = ForegroundApp(package="com.android.settings", activity=".Settings")
OTHER_FG = ForegroundApp(package="com.android.systemui", activity=".StatusBar")


def container(*, scrollable: bool = True) -> UiNode:
    """列表容器：本身没有文字、不动，只提供"这里能滚"与"起点在里面"。"""
    return UiNode(
        index=0,
        class_name="androidx.recyclerview.widget.RecyclerView",
        scrollable=scrollable,
        bounds=(0, 240, 1080, 2100),
    )


def rows(start: int, *, count: int = 6, pitch: int = 200, offset: int = 0) -> list[UiNode]:
    return [
        UiNode(
            index=index + 1,
            text=f"项目{start + index}",
            bounds=(60, 300 + offset + index * pitch, 1020, 480 + offset + index * pitch),
        )
        for index in range(count)
    ]


def list_snap(*nodes: UiNode) -> MobileSnapshot:
    return snap(SCROLL_FG, *nodes)


UP = ((540, 1800), (540, 900))  # 手指往上划


def test_swipe_direction_matches_finger() -> None:
    """手指上划 → 内容**跟着**上移 → 节点 y 变小。位移与手势同号，写反会让每次滚动都判错。"""
    verdict = verify_swipe(
        list_snap(container(), *rows(1)),
        list_snap(container(), *rows(2)),
        *UP,
    )

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "confirmed"
    assert verdict.evidence == "content_shift"
    assert verdict.movement.measurable is True
    assert verdict.movement.moved is True
    assert verdict.movement.px == -200
    assert verdict.movement.direction == "up"
    assert "上移 200px" in verdict.detail


def test_swipe_down_is_confirmed_with_positive_shift() -> None:
    """反过来的方向必须也能过：只有一条"向上"的用例，符号写反了照样全绿。"""
    verdict = verify_swipe(
        list_snap(container(), *rows(2)),
        list_snap(container(), *rows(1)),
        (540, 900),
        (540, 1800),
    )

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "confirmed"
    assert verdict.movement.px == 200
    assert verdict.movement.direction == "down"


def test_swipe_horizontal_page_turn_is_confirmed_by_replacement() -> None:
    """桌面翻页：前后没有共同节点，位移测不出，但整屏被换掉是明确的证据。"""
    verdict = verify_swipe(
        snap(OTHER_FG, *rows(1)),
        snap(OTHER_FG, *rows(11)),
        (900, 1200),
        (200, 1200),
    )

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "confirmed"
    assert verdict.evidence == "content_replaced"
    assert verdict.movement.measurable is False


def test_swipe_with_only_a_toast_is_not_a_scroll() -> None:
    """界面确实变了（多了个 Toast），但内容没位移：这是最常见的假阳性。"""
    toast = UiNode(index=99, text="已保存", bounds=(300, 1000, 800, 1100))
    verdict = verify_swipe(
        list_snap(container(), *rows(1)),
        list_snap(container(), *rows(1), toast),
        *UP,
    )

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "no_movement"
    assert verdict.movement.measurable is True
    assert verdict.movement.moved is False


def test_swipe_below_threshold_is_no_movement() -> None:
    """5px 的位移是噪声（布局重排/回弹），不是滚动。"""
    verdict = verify_swipe(
        list_snap(container(), *rows(1)),
        list_snap(container(), *rows(1, offset=-5)),
        *UP,
    )

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "no_movement"
    assert verdict.movement.px == -5


def test_swipe_at_bottom_says_no_movement_without_calling_it_failure() -> None:
    """到底了：测过、没动。文案要给出下一步，且不许出现"失败"。"""
    verdict = verify_swipe(
        list_snap(container(), *rows(1)),
        list_snap(container(), *rows(1)),
        *UP,
    )

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "no_movement"
    assert "边界" in verdict.detail
    assert "不要连续重发" in verdict.detail
    assert "失败" not in verdict.detail


def test_unmeasurable_screen_is_not_reported_as_no_movement() -> None:
    """只有容器一个节点：测不出位移。**绝不能**说成"没动"（那是没测就下结论）。"""
    verdict = verify_swipe(list_snap(container()), list_snap(container()), *UP)

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient_evidence"
    assert verdict.movement.measurable is False
    assert verdict.movement.moved is False
    assert "无法测量" in verdict.detail
    assert "不是「没动」" in verdict.detail


def test_swipe_on_non_scrollable_area_is_inert() -> None:
    """起点不在任何可滚动容器里、界面也没变：与"本来就滚不动"一致。"""
    text = UiNode(index=0, text="一段静态说明", bounds=(60, 900, 1020, 1100))
    verdict = verify_swipe(snap(SCROLL_FG, text), snap(SCROLL_FG, text), *UP)

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "inert_target"


def test_swipe_that_navigates_is_unexpected_screen() -> None:
    """从边缘起手被系统当成返回：前台变了，绝不能报"滚动成功"。"""
    verdict = verify_swipe(
        list_snap(container(), *rows(1)),
        snap(OTHER_FG, *rows(1)),
        *UP,
    )

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "unexpected_screen"
    assert "不是滚动" in verdict.detail


def test_swipe_with_reverse_shift_is_not_confirmed() -> None:
    """内容朝反方向走了：回弹/页面刷新，不构成滚动证据。"""
    verdict = verify_swipe(
        list_snap(container(), *rows(2)),
        list_snap(container(), *rows(1)),
        *UP,
    )

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient_evidence"
    assert verdict.evidence == "reverse_shift"
    assert "反方向" in verdict.detail


def test_unstable_snapshot_gives_up_the_conclusion() -> None:
    """惯性没停：即便测到 200px 也不认——那份快照不是最终状态。"""
    verdict = verify_swipe(
        list_snap(container(), *rows(1)),
        list_snap(container(), *rows(2)),
        *UP,
        stable=False,
    )

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient_evidence"
    assert verdict.evidence == "unstable"
    assert "没有静止" in verdict.detail
    # 位移照实记录，但结论不放行：这正是三轴分离的意义。
    assert verdict.movement.px == -200


# —— content_shift 的测量细节 ——


def test_content_shift_ignores_index_and_bounds_are_not_identity() -> None:
    before = list_snap(container(), *rows(1))
    after = list_snap(container(), *rows(2))
    # index 全变了也必须能配上：index 是过滤后的序号，会随滚动整体后移。
    reindexed = [
        node.model_copy(update={"index": node.index + 50}) for node in after.nodes
    ]
    assert content_shift(before, list_snap(*reindexed)).matched == content_shift(before, after).matched


def test_content_shift_skips_ambiguous_duplicate_groups() -> None:
    """两个"WLAN"一进一出时，按 y 排序配对会得到方向相反的位移——这种证据不如不要。"""
    before = snap(
        SCROLL_FG,
        UiNode(index=0, text="WLAN", bounds=(60, 300, 500, 400)),
        UiNode(index=1, text="WLAN", bounds=(60, 500, 500, 600)),
    )
    after = snap(SCROLL_FG, UiNode(index=0, text="WLAN", bounds=(60, 100, 500, 200)))

    assert content_shift(before, after).matched == 0


def test_content_shift_median_survives_one_outlier() -> None:
    """一个节点被单独重排（位移 -900）不能把整屏位移带偏。"""
    before = list_snap(*rows(1))
    moved = [node.model_copy(update={"bounds": (60, node.bounds[1] - 200, 1020, node.bounds[3] - 200)}) for node in rows(1)]
    outlier = moved[0].model_copy(update={"bounds": (60, 300 - 900, 1020, 480 - 900)})
    after = list_snap(outlier, *moved[1:])

    assert content_shift(before, after).dy == -200


def test_boundary_residual_movement_is_not_confirmed() -> None:
    """真机实测：在列表边界上每次滑动都会留下 41~71px 的残位移（橡皮筋/局部重排），
    而且连着划会来回抵消、净位移为 0。24px 的绝对地板拦不住它，所以阈值要随视口缩放。

    这条用例锁的是**真机数据**，不是想象：容器高 1860px → 阈值 93px → 60px 判 no_movement。
    """
    verdict = verify_swipe(
        list_snap(container(), *rows(1)),
        list_snap(container(), *rows(1, offset=-60)),
        *UP,
    )

    assert verdict.verification == "no_movement"
    assert verdict.movement.threshold_px > 60
    assert verdict.movement.moved is False


def test_real_scroll_still_clears_the_relative_threshold() -> None:
    """阈值抬高之后，真机上的真实滚动（122/129/169/235/416/1621px）必须仍然通过。"""
    for px in (122, 235, 416):
        verdict = verify_swipe(
            list_snap(container(), *rows(1)),
            list_snap(container(), *rows(1, offset=-px)),
            *UP,
        )
        assert verdict.verification == "confirmed", px


def test_boundary_residual_movement_is_not_confirmed() -> None:
    """真机实测：在列表边界上每次滑动都会留下 41~71px 的残位移（橡皮筋/局部重排），
    而且连着划会来回抵消、净位移为 0。24px 的绝对地板拦不住它，所以阈值要随视口缩放。

    这条用例锁的是**真机数据**，不是想象：容器高 1860px → 阈值 93px → 60px 判 no_movement。
    """
    verdict = verify_swipe(
        list_snap(container(), *rows(1)),
        list_snap(container(), *rows(1, offset=-60)),
        *UP,
    )

    assert verdict.verification == "no_movement"
    assert verdict.movement.threshold_px > 60
    assert verdict.movement.moved is False


def test_real_scroll_still_clears_the_relative_threshold() -> None:
    """阈值抬高之后，真机上的真实滚动（122/129/169/235/416/1621px）必须仍然通过。"""
    for px in (122, 235, 416):
        verdict = verify_swipe(
            list_snap(container(), *rows(1)),
            list_snap(container(), *rows(1, offset=-px)),
            *UP,
        )
        assert verdict.verification == "confirmed", px
