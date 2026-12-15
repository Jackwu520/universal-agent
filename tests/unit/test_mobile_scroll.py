"""滚动编排工具的契约测试：`mobile_scroll_to` 与 `mobile_swipe_page`。

这两个工具把「滑几屏、滑多远、往哪个方向」从模型手里拿走，放进代码闭环。
守的契约：

1. **找到就给编号**：闭环的产出是节点编号，模型不需要再做任何坐标计算；
2. **找不到时给扫描清单**：8 屏的每屏摘要一次带回，替代"滑一下看一眼"的循环；
3. **到边界是信息不是失败**：连续两屏内容没动 = 折返（auto）或如实报告；
4. **翻页的坐标模型永远不碰**：按页滑动的起点终点全部由代码算。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.worlds.mobile.providers.fake import FakeMobileStore
from universal_agent.extensions.worlds.mobile.resources.model import UiNode
from universal_agent.extensions.worlds.mobile.services.caps import (
    ScrollToArgs,
    SwipePageArgs,
    build_mobile_tools,
)


def _tools(
    store: FakeMobileStore | None = None,
) -> tuple[dict[str, ToolDefinition], FakeMobileStore]:
    fake = store or FakeMobileStore()
    tools = build_mobile_tools(fake, simulated=True)
    return {tool.name: tool for tool in tools}, fake


async def _call_scroll(fake: FakeMobileStore, **kwargs: object) -> ToolOutcome:
    tools, _ = _tools(fake)
    return await tools["mobile_scroll_to"].handler(
        ToolContext(session_id="s_test", turn=0, step=0),
        ScrollToArgs(**kwargs),  # type: ignore[arg-type]
    )


async def _call_page(fake: FakeMobileStore, **kwargs: object) -> ToolOutcome:
    tools, _ = _tools(fake)
    return await tools["mobile_swipe_page"].handler(
        ToolContext(session_id="s_test", turn=0, step=0),
        SwipePageArgs(**kwargs),  # type: ignore[arg-type]
    )


# —— 参数校验 ——


def test_scroll_to_requires_a_target() -> None:
    with pytest.raises(ValidationError):
        ScrollToArgs()


def test_scroll_to_direction_is_constrained() -> None:
    with pytest.raises(ValidationError):
        ScrollToArgs(text="设置", direction="sideways")  # type: ignore[arg-type]


def test_swipe_page_pages_is_capped() -> None:
    with pytest.raises(ValidationError):
        SwipePageArgs(direction="up", pages=10)


# —— mobile_scroll_to ——


async def test_scroll_to_finds_on_first_screen_without_scrolling() -> None:
    fake = FakeMobileStore()
    fake.use_screen("settings")  # 「WLAN」就在当前屏
    outcome = await _call_scroll(fake, text="WLAN")

    assert outcome.is_error is False
    assert "不用滚" in outcome.content
    assert "节点 [" in outcome.content
    # 一次滑动都没发：找到的检查发生在任何滑动之前
    assert not [c for c in fake.calls if c.startswith("swipe")]


async def test_scroll_to_finds_after_scrolling_and_reports_the_node() -> None:
    fake = FakeMobileStore()
    fake.use_screen("list")  # 三页：项目1-6 / 2-7 / 3-8，每滑一屏 advance 一行
    # 找「项目7」：只存在于第二页，且与起始屏的「项目1-6」没有子串关系（不会被弱匹配骗到）
    outcome = await _call_scroll(fake, text="项目7")

    assert outcome.is_error is False
    assert "滑了 1 屏后找到" in outcome.content
    assert "mobile_tap(node=" in outcome.content
    assert fake._page == 1  # 只滑了一屏就停：目标在第二页


async def test_scroll_to_reports_every_screen_when_target_missing() -> None:
    fake = FakeMobileStore()
    fake.use_screen("list")
    outcome = await _call_scroll(fake, text="不存在的行", max_screens=6)

    assert outcome.is_error is True
    assert "也没有找到「不存在的行」" in outcome.content
    # 扫描清单必须真的带回：模型从这些行里认目标在哪一屏，
    # 替代"滑一下、observe、再滑"的十几轮循环
    assert "起始屏：" in outcome.content
    assert outcome.content.count("第 ") >= 1
    assert "项目" in outcome.content  # 摘要里是真实节点文字


async def test_scroll_to_flips_direction_when_bottom_reached() -> None:
    fake = FakeMobileStore()
    fake.use_screen("list")
    fake.use_page(2)  # 起步就在最后一页：往下找会立刻触底
    outcome = await _call_scroll(fake, text="项目1", max_screens=6)

    # 折返被记录进扫描清单。假设备的 advance 模式不看手指方向，折返后同样触底，
    # 所以最终如实报告"没找到"——不假装成功，也不把折返当成果。
    assert "折返" in outcome.content
    assert outcome.is_error is True


async def test_scroll_to_refuses_when_screen_is_off() -> None:
    fake = FakeMobileStore()
    fake.set_screen_state(screen="off", keyguard=False)
    outcome = await _call_scroll(fake, text="设置")

    assert outcome.is_error is True
    assert "熄灭" in outcome.content or "锁屏" in outcome.content


async def test_scroll_to_refuses_sensitive_target() -> None:
    fake = FakeMobileStore()
    fake.set_screen(
        foreground=None,
        nodes=[
            UiNode(
                index=0,
                text="确认支付",
                clickable=True,
                bounds=(60, 400, 1020, 520),
            )
        ],
        total_nodes=1,
    )
    outcome = await _call_scroll(fake, text="确认支付")

    assert outcome.is_error is True
    assert "拒绝" in outcome.content


async def test_scroll_to_survives_unstable_scroll() -> None:
    fake = FakeMobileStore()
    fake.use_screen("list")
    fake.set_unstable(True)
    outcome = await _call_scroll(fake, text="项目7")

    assert outcome.is_error is True
    assert "没有静止" in outcome.content


# —— mobile_swipe_page ——


async def test_swipe_page_moves_content_one_page() -> None:
    fake = FakeMobileStore()
    fake.use_screen("list")  # 行高 200px：位移是可预测的样本
    outcome = await _call_page(fake, direction="up")

    assert outcome.is_error is False
    assert "第 1 页" in outcome.content
    assert "内容上移 200px" in outcome.content
    assert fake._page == 1


async def test_swipe_page_reports_boundary_without_faking_success() -> None:
    fake = FakeMobileStore()
    fake.use_screen("list")
    fake.use_page(2)  # 已在最后一页：再往上滑没有内容
    outcome = await _call_page(fake, direction="up", pages=2)

    assert outcome.is_error is True
    assert "到边界" in outcome.content or "没有位移" in outcome.content


async def test_swipe_page_horizontally_keeps_points_inside_safe_area() -> None:
    fake = FakeMobileStore()
    fake.use_screen("list")
    # 假设备列表对横滑没有内容变化（advance 只走竖滑路径），所以判定是 no_movement；
    # 这里守的是**几何**：起点在右、终点在左（left=手指从右往左），
    # 且两端都落在左右手势带之内，y 固定在屏幕中线。
    await _call_page(fake, direction="left", pages=1)

    swipes = [c for c in fake.calls if c.startswith("swipe:")]
    assert len(swipes) == 1
    parts = swipes[0].split(":")[1].split(",")
    start_x, start_y, end_x, end_y, duration = (int(p) for p in parts[:5])
    assert start_x > end_x
    # 手势 y 走容器车道：fake 列表容器 bounds=(0,240,1080,2100)，竖直中心 1170
    assert start_y == end_y == 1170
    # 左右手势带各留 20dp（density 420 → 52px），起点终点必须避开
    assert 52 <= end_x < start_x <= 1080 - 52 - 1
    assert duration == 300


async def test_swipe_page_aims_at_the_container_with_most_content() -> None:
    """双 pane 布局回归（真机 2026-12-08 教训）：横屏平板上屏幕中线往往落在
    右侧详情 pane 上，手势必须走「罩住节点最多的可滚动容器」的车道，
    而不是想当然滑屏幕中线。"""
    fake = FakeMobileStore()
    left_pane = UiNode(
        index=0,
        class_name="androidx.recyclerview.widget.RecyclerView",
        scrollable=True,
        bounds=(0, 240, 520, 2100),
    )
    left_rows = [
        UiNode(
            index=i + 1,
            text=f"应用{i}",
            class_name="android.widget.TextView",
            bounds=(20, 300 + i * 180, 500, 440 + i * 180),
        )
        for i in range(9)
    ]
    right_pane = UiNode(
        index=98,
        class_name="androidx.recyclerview.widget.RecyclerView",
        scrollable=True,
        bounds=(540, 240, 1080, 2100),
    )
    right_details = [
        UiNode(
            index=99 + i,
            text=f"详情{i}",
            class_name="android.widget.TextView",
            bounds=(560, 300 + i * 320, 1060, 560 + i * 320),
        )
        for i in range(5)
    ]
    fake.set_screen(
        foreground=None,
        nodes=[left_pane, *left_rows, right_pane, *right_details],
        total_nodes=16,
    )
    await _call_page(fake, direction="up", pages=1)

    swipe = next(c for c in fake.calls if c.startswith("swipe:"))
    x = int(swipe.split(":")[1].split(",")[0])
    assert 0 < x < 520  # 手势落在左列表 pane，而不是屏幕中线 540


# —— 界面测不出时必须诚实（真机事故回归：炉石界面上"位移 0px 的成功翻页"）——


async def test_swipe_page_on_empty_tree_does_not_claim_success() -> None:
    """空树（游戏/自绘界面）翻页：测不出位移就中断，不许拼成成功。"""
    fake = FakeMobileStore()
    fake.set_screen(foreground=None, nodes=[], total_nodes=0)
    outcome = await _call_page(fake, direction="up", pages=1)

    assert outcome.is_error is True
    assert "翻到第 1 页时" in outcome.content
    assert "没有任何节点" in outcome.content  # verify_swipe 的原话带恢复建议


async def test_swipe_page_survives_reverse_bounce() -> None:
    """内容反向移动（回弹/页面自刷）：MISMATCH，不算翻页成功。"""
    fake = FakeMobileStore()
    fake.use_screen("list")
    fake.use_page(1)  # 从中间页出发：第一页反向会被"到顶"夹成 no_movement
    fake.set_scroll_behavior("reverse")
    outcome = await _call_page(fake, direction="up", pages=1)

    assert outcome.is_error is True
    assert "翻到第 1 页时" in outcome.content
    assert "方向与手势相反" in outcome.content
