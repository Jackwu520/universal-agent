"""`mobile_set_wheel` 的契约测试：闭环的每条出路都要有名字。

真机教训都在这里固化：

- 刻度随 App 而变，所以闭环必须**现场标定**——假滚轮的"一格多少像素"由测试写死，
  正是为了断言"代码学会的刻度"等于"测试规定的刻度"；
- 方向可能猜反（手指上滑未必是数值增大），第一次真拨动之后必须纠正；
- 拨不到必须如实说"停在几、见过哪些值"，绝不假装成功；
- 换屏导致滚轮消失时不能假装拨成功。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from universal_agent.extensions.capabilities.contracts.types import (
    ActionStatus,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.worlds.mobile.providers.fake import FakeMobileStore
from universal_agent.extensions.worlds.mobile.resources.attachments import AttachmentStore
from universal_agent.extensions.worlds.mobile.services.caps import WheelArgs, build_mobile_tools

WHEEL_ID = "com.fake.wheel:id/picker"
HOURS = [f"{value:02d}时" for value in range(1, 13)]  # 12 小时制："01时"…"12时"


def _tools(
    tmp_path: Path, *, view_by_default: bool = False
) -> tuple[dict[str, ToolDefinition], FakeMobileStore]:
    attachments = AttachmentStore(tmp_path / "attachments", workspace_root=tmp_path)
    fake = FakeMobileStore(attachments=attachments)
    tools = build_mobile_tools(
        fake, simulated=True, attachments=attachments, view_by_default=view_by_default
    )
    return {tool.name: tool for tool in tools}, fake


async def _invoke(tool: ToolDefinition, args: object) -> ToolOutcome:
    return await tool.handler(ToolContext(session_id="s_test", turn=0, step=0), args)


def _wheel_args(**overrides: object) -> WheelArgs:
    return WheelArgs(resource_id=WHEEL_ID, **{"value": "09时", **overrides})  # type: ignore[arg-type]


async def test_set_wheel_reaches_the_target_and_learns_the_pitch(tmp_path: Path) -> None:
    """从「03时」拨到「09时」：第一滑探出刻度，第二滑按学到的刻度收尾。"""
    tools, fake = _tools(tmp_path)
    fake.install_wheel(values=HOURS, index=2, pitch_px=150)  # 起始「03时」

    outcome = await _invoke(tools["mobile_set_wheel"], _wheel_args(value="9时"))

    assert not outcome.is_error
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.SUCCEEDED
    assert outcome.action.observed["verification"] == "confirmed"
    # 单次拖动封顶为滚轮高度（触点必须在滚轮内）：第一滑 482px 走 3 格，第二滑补齐。
    assert "「03时」→「06时」" in outcome.content, "第一滑按起步估计走，历史要如实记"
    assert "「06时」→「09时」" in outcome.content
    assert "与目标「9时」一致" in outcome.content
    # 现场标定生效：学会的刻度（700px/4格=175）让第二滑 350px 正好走 2 格，总共两滑到位。
    swipes = [call for call in fake.calls if call.startswith("swipe:")]
    assert len(swipes) == 2
    node = fake.nodes[0]
    assert node.text == "09时"


async def test_set_wheel_says_so_when_already_at_the_value(tmp_path: Path) -> None:
    tools, fake = _tools(tmp_path)
    fake.install_wheel(values=HOURS, index=8)  # 起始「09时」

    outcome = await _invoke(tools["mobile_set_wheel"], _wheel_args())

    assert not outcome.is_error
    assert outcome.action is not None
    assert outcome.action.observed["verification"] == "already_satisfied"
    assert "已经在「09时」" in outcome.content
    assert not [call for call in fake.calls if call.startswith("swipe:")], "不用拨就不该碰设备"


async def test_set_wheel_refuses_a_node_that_is_not_a_wheel(tmp_path: Path) -> None:
    tools, fake = _tools(tmp_path)
    fake.use_screen("home")  # 桌面上没有滚轮

    outcome = await _invoke(tools["mobile_set_wheel"], WheelArgs(text="设置", value="09时"))

    assert outcome.is_error
    assert "不是滚轮" in outcome.content
    assert "mobile_swipe" in outcome.content, "要告诉模型列表滚动该用哪个工具"


async def test_set_wheel_corrects_a_guessed_wrong_direction(tmp_path: Path) -> None:
    """手指上滑在这个轮子上是数值减小：第一滑会走错，闭环必须纠正回来。"""
    tools, fake = _tools(tmp_path)
    fake.install_wheel(values=HOURS, index=2, pitch_px=150, inverted=True)

    outcome = await _invoke(tools["mobile_set_wheel"], _wheel_args())

    assert not outcome.is_error
    # 走反的那一滑如实入账；跨了环绕（03时→12时）也能靠"到目标的距离"纠正回来。
    assert "「03时」→「12时」" in outcome.content, "第一滑走反了，历史要如实记"
    assert "「11时」→「09时」" in outcome.content
    assert fake.nodes[0].text == "09时"


async def test_set_wheel_reports_a_wheel_it_cannot_turn(tmp_path: Path) -> None:
    """拨不动的轮子：如实报"停在几、见过哪些值"，并且不要把 10 次尝试全烧完。"""
    tools, fake = _tools(tmp_path)
    fake.install_wheel(values=["03时"], index=0, pitch_px=150)  # 只有一个值的死轮

    outcome = await _invoke(tools["mobile_set_wheel"], _wheel_args())

    assert outcome.is_error
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.MISMATCH
    assert outcome.action.observed["verification"] == "insufficient"
    assert "停在「03时」" in outcome.content
    assert "这个轮子出现过的值：03时" in outcome.content
    swipes = [call for call in fake.calls if call.startswith("swipe:")]
    assert len(swipes) == 4, "两滑没动换方向、再两滑没动就收手"


async def test_set_wheel_honestly_fails_when_the_wheel_leaves_the_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """拨动途中页面被带走：不能假装拨成功。"""
    tools, fake = _tools(tmp_path)
    fake.install_wheel(values=HOURS, index=2, pitch_px=150)
    real_swipe = fake.swipe

    async def swipe_then_leave(
        start_x: int, start_y: int, end_x: int, end_y: int, duration_ms: int
    ) -> object:
        result = await real_swipe(start_x, start_y, end_x, end_y, duration_ms)
        fake.use_screen("home")  # 第一次拨动后整个页面被带走
        return result

    monkeypatch.setattr(fake, "swipe", swipe_then_leave)

    outcome = await _invoke(tools["mobile_set_wheel"], _wheel_args())

    assert outcome.is_error
    assert "滚轮不在屏幕上了" in outcome.content
    assert "不要盲目重发" in outcome.content


async def test_set_wheel_is_refused_on_a_dark_screen(tmp_path: Path) -> None:
    tools, fake = _tools(tmp_path)
    fake.install_wheel(values=HOURS, index=2)
    fake.set_screen_state(screen="off")

    outcome = await _invoke(tools["mobile_set_wheel"], _wheel_args())

    assert outcome.is_error
    assert not [call for call in fake.calls if call.startswith("swipe:")], "看不见就不拨"


async def test_set_wheel_failure_attaches_the_screen_after_it(tmp_path: Path) -> None:
    """拨不到时的"动作后的屏幕"：模型要靠它判断是该改写法还是该重新观察。"""
    pytest.importorskip("PIL", reason="附图需要 Pillow 压缩截图")
    tools, fake = _tools(tmp_path, view_by_default=True)
    fake.install_wheel(values=["03时"], index=0)

    outcome = await _invoke(tools["mobile_set_wheel"], _wheel_args())

    assert outcome.is_error
    assert len(outcome.images) == 1
    assert outcome.images[0].caption == "动作后的屏幕"
