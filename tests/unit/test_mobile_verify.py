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

from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.worlds.mobile.resources.model import (
    DeviceInfo,
    ForegroundApp,
    MobileSnapshot,
    UiNode,
)
from universal_agent.extensions.worlds.mobile.services.verify import (
    ValueChange,
    content_shift,
    field_text,
    hit_test,
    node_fingerprint,
    normalize_wheel_value,
    same_node,
    text_occurrences,
    value_change_phrase,
    value_changes,
    verify_back,
    verify_cleared,
    verify_home,
    verify_set_text,
    verify_swipe,
    verify_tap,
    wheel_value,
    wheel_value_number,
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


def test_tap_on_empty_tree_is_not_a_legitimate_noop() -> None:
    """树为空时不能说"点空白符合预期"：那是把"我不知道"包装成"我确认了"。

    真机复现：亮屏但树为空（自绘界面 / dump 没读到）时盲点一下，屏幕毫无变化，
    旧逻辑返回 succeeded「点空白本来就是 no-op」。空树的语义是"这一屏我读不出来"，
    不是"这一屏确实没东西"——所以只能报"测不出"。
    """
    verdict = verify_tap(snap(LAUNCHER), snap(LAUNCHER), 1000, 2000)

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient"
    assert verdict.evidence == "empty_tree"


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
    # 这句建议在真机上误导过模型：滚轮的值明明变了，却被它劝住不敢再滑。
    assert "不要连续重发" not in verdict.detail
    assert "失败" not in verdict.detail


# —— 滑动改的是值，不是位置 ——
#
# 真机（小米平板 5 / com.android.deskclock 的「添加闹钟」页）：三个时间轮是三个
# NumberPicker，text 就是当前值。拨动小时轮，节点位置一动不动，只有文字从「07时」
# 变成「05时」。下面的坐标照抄真机 dump（竖屏）。


def wheel(text: str, name: str, bounds: tuple[int, int, int, int]) -> UiNode:
    return UiNode(
        index=0,
        text=text,
        resource_id=f"com.android.deskclock:id/{name}",
        class_name="android.widget.NumberPicker",
        clickable=True,
        scrollable=True,
        bounds=bounds,
    )


CANCEL = button("取消", (276, 686, 359, 769))
OK = button("确定", (700, 686, 800, 769))
TITLE = button("添加闹钟", (721, 679, 885, 734), clickable=False)
AMPM = wheel("上午", "amPm", (100, 782, 400, 1324))
HOUR = wheel("07时", "hour", (400, 782, 680, 1324))
MINUTE = wheel("26分", "minute", (680, 782, 960, 1324))


def alarm_page(hour: UiNode, remaining: str = "8小时56分钟后响铃") -> MobileSnapshot:
    future = UiNode(
        index=0,
        text=remaining,
        resource_id="com.android.deskclock:id/alarm_in_future",
        bounds=(400, 734, 690, 776),
    )
    return snap(SETTINGS, CANCEL, OK, TITLE, future, AMPM, hour, MINUTE)


def test_swipe_on_a_wheel_reports_the_value_change_not_no_movement() -> None:
    """滚轮滑动生效时位移是 0：必须报"值变了"，绝不能报"没动"。"""
    before = alarm_page(HOUR)
    after = alarm_page(wheel("05时", "hour", HOUR.bounds or (0, 0, 0, 0)), "6小时56分钟后响铃")
    verdict = verify_swipe(before, after, (540, 900), (540, 1300))

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "confirmed"
    assert verdict.evidence == "value_changed"
    # 位移测量只看滚动容器内部（chrome 投毒修正）：fake 滚轮是单个节点、
    # 没有可配对的行，位移测不出；"值变了"是独立通道的结论，不受影响。
    assert verdict.movement.measurable is False
    assert verdict.movement.moved is False
    assert verdict.movement.px == 0
    assert "「07时」→「05时」" in verdict.detail
    assert "滚轮" in verdict.detail


def test_swipe_that_changes_nothing_on_a_wheel_is_still_no_movement() -> None:
    """只加了"值变了"这一条路，不代表滚轮上的滑动永远成功：值和位置都没变就是没动。"""
    before = alarm_page(HOUR)
    verdict = verify_swipe(before, alarm_page(HOUR), (540, 900), (540, 1300))

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "no_movement"
    assert "没有任何控件的值变化" in verdict.detail


def test_wheel_change_with_almost_no_static_nodes_is_still_a_value_change() -> None:
    """整屏只剩一个不动的节点，位移测不出：一两个值变了，比"整屏替换"说得准。"""
    before = snap(SETTINGS, OK, HOUR)
    after = snap(SETTINGS, OK, wheel("05时", "hour", HOUR.bounds or (0, 0, 0, 0)))
    verdict = verify_swipe(before, after, (540, 900), (540, 1300))

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.evidence == "value_changed"
    assert verdict.movement.measurable is False


def test_tap_on_a_wheel_without_change_says_to_swipe() -> None:
    """时间盘点多少次都没反应：文案要直接告诉模型这是滚轮、得滑。"""
    verdict = verify_tap(alarm_page(HOUR), alarm_page(HOUR), 540, 1000)

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "no_effect"
    assert "滚轮" in verdict.detail
    assert "滑动" in verdict.detail


def test_value_changes_need_a_slot_that_is_unique_on_both_sides() -> None:
    """列表里十几行共用一个 id：按 id 配对会把这一行和那一行凑成一对，凭空造出"值变了"。"""
    first = UiNode(index=0, text="蓝牙", resource_id="android:id/title", bounds=(0, 0, 500, 100))
    second = UiNode(
        index=1, text=" WLAN", resource_id="android:id/title", bounds=(0, 100, 500, 200)
    )
    before = snap(LAUNCHER, first, second)
    after = snap(LAUNCHER, second, first)

    assert value_changes(before, after) == []


def test_value_changes_fall_back_to_class_and_place_when_there_is_no_id() -> None:
    """没有 id 的控件退到"类名 + 位置"：自绘滚轮、第三方控件常常不给 resource_id。"""
    before = snap(
        LAUNCHER,
        UiNode(index=0, text="07", class_name="android.widget.TextView", bounds=(0, 0, 100, 100)),
    )
    after = snap(
        LAUNCHER,
        UiNode(index=0, text="05", class_name="android.widget.TextView", bounds=(0, 0, 100, 100)),
    )

    changes = value_changes(before, after)
    assert [(change.label, change.before, change.after) for change in changes] == [
        ("TextView", "07", "05")
    ]


def test_value_changes_ignore_vision_candidates_and_untouched_controls() -> None:
    guessed = UiNode(index=0, text="播放", source="vision", bounds=(10, 10, 10, 10))
    same = button("确定", (700, 686, 800, 769))
    before = snap(LAUNCHER, guessed, same)
    after = snap(LAUNCHER, button("暂停", (10, 10, 10, 10)), same)

    assert value_changes(before, after) == []


def test_wheel_value_helpers_judge_by_text_not_by_pixels() -> None:
    """滚轮值的判等与瞄准：「09时」=「9时」，「12时」≠「12分」；数字只用于瞄准。"""
    assert normalize_wheel_value("09时") == normalize_wheel_value("9时")
    assert normalize_wheel_value("12时") != normalize_wheel_value("12分")
    assert normalize_wheel_value(" 上午 ") == "上午"
    assert normalize_wheel_value("00分") == "0分"
    assert wheel_value_number("03时") == 3
    assert wheel_value_number("35分") == 35
    assert wheel_value_number("上午") is None
    assert wheel_value(UiNode(index=0, desc="下午")) == "下午"


def test_same_node_matches_by_bounds_then_by_resource_id() -> None:
    """拨动期间重抓的快照要能找回同一个滚轮：先按（bounds, 类名），退到 resource_id。"""
    before = wheel("03时", "hour", (400, 782, 680, 1324))
    stayed = snap(SETTINGS, wheel("09时", "hour", (400, 782, 680, 1324)))
    found = same_node(stayed, before)
    assert found is not None and found.text == "09时"

    # bounds 变了但 id 相同：树重排后的同一个轮子，退到 id 找回。
    shifted = snap(SETTINGS, wheel("09时", "hour", (400, 700, 680, 1240)))
    found = same_node(shifted, before)
    assert found is not None and found.text == "09时"

    # id 也不同、bounds 也不同：那就是别的东西，不能假装是它。
    minute = snap(
        SETTINGS,
        wheel("09分", "minute", (400, 700, 680, 1240)),
    )
    assert same_node(minute, before) is None


def test_value_change_phrase_only_calls_them_wheels_when_the_class_says_so() -> None:
    """类名是 NumberPicker，"这是滚轮"就是量出来的；不是，那只是推测，措辞要留余地。"""
    measured = value_change_phrase(
        [ValueChange(label="hour", before="07时", after="05时", wheel=True)]
    )
    guessed = value_change_phrase([ValueChange(label="n", before="开", after="关")])

    assert "这些是滚轮（NumberPicker）" in measured
    assert "通常是滚轮、计数器、开关一类的控件" in guessed
    assert "NumberPicker" not in guessed
    assert "这一下滑动生效了" in measured and "这一下滑动生效了" in guessed


def test_value_change_phrase_keeps_the_total_when_there_are_many_changes() -> None:
    """例子只列前三个，但总数不能丢：模型靠它判断是"调了一个值"还是"整屏都换了"。"""
    changes = [
        ValueChange(label="n", before=f"旧{index}", after=f"新{index}") for index in range(5)
    ]
    phrase = value_change_phrase(changes)

    assert "同一位置上有 5 处文字变了" in phrase
    assert "「旧2」→「新2」" in phrase
    assert "旧3" not in phrase
    assert "等 5 处" in phrase
    assert "这一下滑动生效了" in phrase
    # 整批文字换了就不是"滚轮改了一个值"，不能把模型往"继续滑就能调"上带。
    assert "滚轮" not in phrase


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
    reindexed = [node.model_copy(update={"index": node.index + 50}) for node in after.nodes]
    assert (
        content_shift(before, list_snap(*reindexed)).matched == content_shift(before, after).matched
    )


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
    moved = [
        node.model_copy(update={"bounds": (60, node.bounds[1] - 200, 1020, node.bounds[3] - 200)})
        for node in rows(1)
    ]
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


# —— 清空输入框 ——


def field(text: str, *, bounds: tuple[int, int, int, int] = (0, 100, 1000, 200)) -> UiNode:
    return UiNode(index=0, text=text, class_name="android.widget.EditText", bounds=bounds)


def test_field_text_only_looks_at_input_fields() -> None:
    """页面上的标题、提示语不会因为清空而变化，算进来会把"没变"和"清了"混起来。"""
    assert field_text(snap(SETTINGS, field("abc"), button("标题", (0, 0, 100, 50)))) == "abc"


def test_clearing_the_field_is_confirmed() -> None:
    verdict = verify_cleared(snap(SETTINGS, field("美国总统")), snap(SETTINGS, field("")))
    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "confirmed"
    assert verdict.evidence == "field_emptied"


def test_nothing_to_clear_is_not_a_success() -> None:
    verdict = verify_cleared(snap(SETTINGS, field("")), snap(SETTINGS, field("")))
    assert verdict.verification == "insufficient"
    assert verdict.evidence == "field_already_empty"


def test_partial_clear_is_insufficient_not_success() -> None:
    """光标不在末尾时只删掉一部分：模型要知道还得再清一次，而不是以为干净了。"""
    verdict = verify_cleared(snap(SETTINGS, field("abcdef")), snap(SETTINGS, field("abc")))
    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient"
    assert verdict.evidence == "field_partially_cleared"


def test_cleared_field_showing_its_hint_is_confirmed_not_partial() -> None:
    """空着的 EditText 会把提示语当 text 读出来（手机知识库 C6，MIUI 实测）。

    「hello」→「搜索…」：剩下的不是原内容的一部分，说明原内容清掉了；
    按"变短就算只清了一部分"会得到一个假阴性。
    """
    verdict = verify_cleared(snap(SETTINGS, field("hello")), snap(SETTINGS, field("搜索…")))

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "confirmed"
    assert verdict.evidence == "field_shows_hint"
    assert "提示语" in verdict.detail


def test_cleared_after_the_foreground_changed_is_not_confirmed() -> None:
    """前台都换了：那个空输入框已经不是原来那个，不能据此宣布"清空成功"。"""
    verdict = verify_cleared(snap(SETTINGS, field("hello")), snap(LAUNCHER, field("")))

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient"
    assert verdict.evidence == "unexpected_screen"
    assert "前台" in verdict.detail


def test_unchanged_field_is_no_effect_and_points_at_focus() -> None:
    verdict = verify_cleared(snap(SETTINGS, field("abc")), snap(SETTINGS, field("abc")))
    assert verdict.verification == "no_effect"
    assert "焦点" in verdict.detail


def test_truncated_snapshot_gives_up_instead_of_claiming_failure() -> None:
    after = snap(SETTINGS, field("abc"))
    after = after.model_copy(update={"truncated": True})
    verdict = verify_cleared(snap(SETTINGS, field("abc")), after)
    assert verdict.verification == "insufficient_evidence"


# —— 替换式输入（mobile_set_text） ——
#
# 这三条对应真机上搜索框的三种结局：填对了、拼在旧内容后面、根本没进去。


def test_set_text_is_confirmed_when_the_field_holds_exactly_the_text() -> None:
    """提示语「搜索…」被真内容顶掉：框里正好是目标，就该算成功。"""
    verdict = verify_set_text(snap(SETTINGS, field("搜索…")), snap(SETTINGS, field("北京")), "北京")

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "confirmed"
    assert verdict.evidence == "field_replaced"


def test_set_text_catches_the_leftover_prefix_instead_of_claiming_success() -> None:
    """清空没生效时框里是「旧内容+新内容」——这种"成功"会搜出错词，必须说清。"""
    verdict = verify_set_text(
        snap(SETTINGS, field("上海")), snap(SETTINGS, field("上海北京")), "北京"
    )

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient"
    assert verdict.evidence == "field_prefix_remains"
    assert "别再清" in verdict.detail or "不要重复清空" in verdict.detail


def test_set_text_reports_no_effect_when_nothing_moved() -> None:
    verdict = verify_set_text(snap(SETTINGS, field("abc")), snap(SETTINGS, field("abc")), "hello")

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "no_effect"
    assert verdict.evidence == "no_text_no_change"


# —— 停屏 / 锁屏时的判定 ——
#
# 实测背景（小米平板 5）：屏幕变暗或熄灭时 uiautomator 只剩 SystemUI 的两个遮罩节点，
# 退出码还是 0。于是"满树 → 空壳"会在指纹上表现为"界面变了"——这不是动作的效果。


def _dark(foreground: ForegroundApp | None = None) -> MobileSnapshot:
    return MobileSnapshot(
        device=DEVICE, foreground=foreground, screen="off", keyguard=True, nodes=[]
    )


def test_back_is_not_confirmed_by_the_screen_turning_off() -> None:
    before = snap(SETTINGS, button("WLAN", (0, 0, 100, 100)))
    verdict = verify_back(before, _dark(SETTINGS), "com.fake.launcher")

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient"
    assert verdict.evidence == "screen_not_visible"
    assert "屏幕已熄灭" in verdict.detail


def test_back_on_a_dark_screen_with_unknown_foreground_is_not_a_failure_claim() -> None:
    """连前台都读不到时只能说"无法确认"，不能把看不见当成"没生效"。"""
    verdict = verify_back(_dark(SETTINGS), _dark(SETTINGS), "com.fake.launcher")

    assert verdict.verification == "insufficient"
    assert "无法确认" in verdict.detail


def test_back_with_a_real_foreground_change_still_counts_on_a_dark_screen() -> None:
    """前台来自 dumpsys，熄屏不影响它的可信度：确实换了前台就是离开了原界面。"""
    verdict = verify_back(_dark(SETTINGS), _dark(LAUNCHER), "com.huawei.android.launcher")

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.verification == "confirmed"
    assert "com.huawei.android.launcher" in verdict.detail


def test_tap_verification_still_uses_the_foreground_when_the_screen_is_dark() -> None:
    """verify_tap 本身不判"看不见"（那道门在 capability 层），但把它接到这里的是
    `_after_unseen`。这条只守一个事实：前台变化仍然能作为独立的证据。"""
    before = snap(SETTINGS, ICON)
    after = MobileSnapshot(device=DEVICE, foreground=LAUNCHER, screen="off", nodes=[])
    verdict = verify_tap(before, after, 180, 520)

    assert verdict.verification == "confirmed"
    assert "前台切换到" in verdict.detail


def test_home_on_a_locked_screen_says_the_system_blocks_it() -> None:
    """真机实测：锁屏时按 home 被系统吞掉，前台仍是锁屏后面那个 App。

    旧文案说"可能 home 被应用拦截，也可能界面变化在抓取时已经结束"——两个都是猜；
    现在直接说屏幕状态，并指出这一步要人解锁后重来。
    """
    verdict = verify_home(_dark(SETTINGS), _dark(SETTINGS), "com.miui.home")

    assert verdict.status is ActionStatus.MISMATCH
    assert verdict.verification == "insufficient"
    assert verdict.evidence == "screen_not_visible"
    assert "锁屏" in verdict.detail
    assert "被系统拦下" in verdict.detail


def test_fingerprint_sees_state_changes() -> None:
    """状态变了就是界面变了——即使文字、位置、类名一个字都没动。

    真机上时间盘上滑一格、开关拨一下，改的全是 `selected` / `checked`。
    指纹不含它们时，这些动作全被判成"界面没有任何变化"（26/32 次滑动、
    15/48 次点击），模型于是重试、重试、再重试，最后耗尽 24 步预算。
    """
    base = {"index": 0, "text": "10时", "bounds": (0, 0, 100, 100)}

    off = node_fingerprint(snap(SETTINGS, UiNode(**base)))
    on = node_fingerprint(snap(SETTINGS, UiNode(**base, selected=True)))
    assert off != on, "selected 变化没有被指纹看见"

    assert on != node_fingerprint(snap(SETTINGS, UiNode(**base, checked=True))), (
        "checked 与 selected 必须可区分"
    )
    assert on != node_fingerprint(snap(SETTINGS, UiNode(**base, focused=True))), (
        "focused 变化没有被指纹看见"
    )
    assert on != node_fingerprint(snap(SETTINGS, UiNode(**base, enabled=False))), (
        "按钮变灰是可看见的变化，漏掉它会把'点完按钮禁用'判成没反应"
    )


def test_fingerprint_unchanged_when_nothing_changes() -> None:
    """加了状态维度之后，真正的"没变"仍要判没变，否则反向误判。"""
    base = {"index": 0, "text": "10时", "bounds": (0, 0, 100, 100)}
    same = UiNode(**base, selected=True, enabled=True)
    assert node_fingerprint(snap(SETTINGS, same)) == node_fingerprint(snap(SETTINGS, same))


# —— 视觉候选不是证据（P3 的另一半）——
#
# 视觉只在"树不可用"时补充，所以它**只出现在 observe 的快照里**：写动作后的快照
# 是原始树，没有候选。于是"before 有视觉节点、after 没有"这件事本身会让任何
# 只看节点集合的判据都说"变了"——不管这次点击到底有没有生效。这是结构性必错，
# 不是概率问题。下面四条锁的是同一条边界：**猜出来的东西不能当证据用**。


def vision_node(label: str, x: int, y: int, index: int = 0) -> UiNode:
    """视觉候选长这样：单点 bounds、clickable 是靠假设、没有类名与 id。"""
    return UiNode(index=index, text=label, clickable=True, bounds=(x, y, x, y), source="vision")


def test_vision_candidates_do_not_change_the_fingerprint() -> None:
    """带视觉的 before 与不带视觉的 after，只要树没变就必须判"没变"。"""
    plain = snap(SETTINGS, button("确定", (0, 0, 200, 100)))
    augmented = snap(
        SETTINGS,
        button("确定", (0, 0, 200, 100)),
        vision_node("搜索框", 540, 288, index=1),
    )
    assert node_fingerprint(plain) == node_fingerprint(augmented)


def test_tap_on_vision_candidate_is_not_reported_as_a_dead_control() -> None:
    """视觉落点没反应时不能说"控件无响应"：它连"那里有控件"都只是猜的。"""
    before = snap(SETTINGS, vision_node("搜索框", 540, 288))
    after = snap(SETTINGS, vision_node("搜索框", 540, 288))

    verdict = verify_tap(before, after, 540, 288)

    assert verdict.evidence == "vision_target_no_effect"
    assert verdict.verification == "insufficient"
    assert "视觉落点" in verdict.detail
    assert "mobile_tap(text=" in verdict.detail, "必须给出更可靠的替代路径"


def test_tap_on_vision_candidate_never_claims_the_target_worked() -> None:
    """界面确实变了，也不能归因给这个猜出来的落点。"""
    before = snap(SETTINGS, vision_node("搜索框", 540, 288))
    after = snap(SETTINGS, button("搜索结果", (0, 0, 1080, 400)))

    verdict = verify_tap(before, after, 540, 288)

    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.evidence == "screen_changed_after_visual_tap"
    assert "无法归因" in verdict.detail


def test_vision_candidates_do_not_count_as_typed_text() -> None:
    """小模型写的一句话不能冒充"输入法真的把这个词输进去了"。"""
    before = snap(SETTINGS, button("搜索", (0, 0, 200, 100)))
    after = snap(SETTINGS, vision_node("天气预报", 540, 288))

    assert text_occurrences(before, "天气预报") == 0
    assert text_occurrences(after, "天气预报") == 0


def test_swipe_on_an_empty_tree_is_not_reported_as_unscrollable() -> None:
    """空树时"没有可滚动容器"与"这一屏真的滚不动"是两件事。

    只有视觉候选、没有树节点，正是"树没读到内容"的典型形状；此时说
    "这里本来就滚不动"就把"我不知道"包装成了"我确认了"。
    """
    before = snap(SETTINGS, vision_node("列表", 540, 288))
    after = snap(SETTINGS, vision_node("列表", 540, 288))

    verdict = verify_swipe(before, after, *UP)

    assert verdict.evidence == "empty_tree"
    assert verdict.verification == "insufficient_evidence"
    assert verdict.status is not ActionStatus.SUCCEEDED


# —— 容器内测量回归（真机 2026-12-08：应用管理页的 chrome 投毒）——
#
# 应用管理页：列表外的固定部件（「应用信息」「所有应用」页签、「更多」按钮）
# 每次都配得上且位移为 0。一次快滑把整屏行标签换掉、只重叠 1 行时，静止的
# chrome 以 5:1 把位移中位数压成 0——界面明明滚了十几行，判定却是"没有位移"。
# 修法：位移测量只统计手势所在滚动容器内部的配对。


def _app_row(text: str, top: int, index: int) -> UiNode:
    return UiNode(
        index=index,
        text=text,
        class_name="android.widget.TextView",
        bounds=(326, top, 470, top + 49),
    )


_CHROME = (
    button("应用信息", (1200, 94, 1360, 148), clickable=False),
    button("所有应用", (144, 203, 389, 283), clickable=False),
    button("更多", (0, 1450, 2560, 1560), clickable=False),
)
_CONTAINER = UiNode(
    index=90,
    class_name="androidx.recyclerview.widget.RecyclerView",
    scrollable=True,
    bounds=(0, 304, 2560, 1404),
)


def test_swipe_on_fling_replaced_list_is_not_masked_by_chrome() -> None:
    """快滑换屏（只重叠 1 行）必须判"整屏替换"，不许被 chrome 压成"没动"。"""
    rows_a = [
        _app_row(t, 360 + i * 121, i)
        for i, t in enumerate(
            ["哔哩哔哩", "不背单词", "CCtalk", "超级小爱", "CSDN", "电子邮件", "多看", "翻译"]
        )
    ]
    rows_b = [
        _app_row(t, 360 + i * 121, i)
        for i, t in enumerate(
            [
                "翻译",
                "粉笔四六级",
                "服务与反馈",
                "公众号助手",
                "红果免费短剧",
                "计算器",
                "简约思维",
                "截屏",
            ]
        )
    ]
    before = snap(SETTINGS, _CONTAINER, *rows_a, *_CHROME)
    after = snap(SETTINGS, _CONTAINER, *rows_b, *_CHROME)

    # 与真机一致的手势：手指上滑 660px，起点在容器内
    verdict = verify_swipe(before, after, (1280, 1294), (1280, 634))

    assert verdict.evidence == "content_replaced"
    assert verdict.status is ActionStatus.SUCCEEDED
    assert "整屏内容被替换" in verdict.detail


def test_swipe_measures_rows_inside_container_not_chrome() -> None:
    """慢滚一行时，位移来自容器内的行（-121px），chrome 不参与投票。"""
    rows_a = [
        _app_row(t, 360 + i * 121, i)
        for i, t in enumerate(
            ["哔哩哔哩", "不背单词", "CCtalk", "超级小爱", "CSDN", "电子邮件", "多看"]
        )
    ]
    # 列表前进一行：每行上移 121px，底部新进「飞书」，顶部「哔哩哔哩」滚出容器
    rows_b = [
        _app_row(t, 360 + i * 121, i)
        for i, t in enumerate(
            ["不背单词", "CCtalk", "超级小爱", "CSDN", "电子邮件", "多看", "飞书"]
        )
    ]
    before = snap(SETTINGS, _CONTAINER, *rows_a, *_CHROME)
    after = snap(SETTINGS, _CONTAINER, *rows_b, *_CHROME)

    verdict = verify_swipe(before, after, (1280, 1294), (1280, 634))

    assert verdict.evidence == "content_shift"
    assert verdict.status is ActionStatus.SUCCEEDED
    assert verdict.movement.px <= -55  # 方向与手势一致，量级超过阈值
