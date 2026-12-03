"""Mock World 的验收：第二个世界接进来，Core 一行没改。

测三件事：

1. 动作返回新状态（IoT 的真实形态：动作之后要读新状态才算完成）；
2. 输出是结构化的（`output_model` 的第一个真实用户）；
3. **同一个 Agent Loop 直接跑得动**——事件序列与调用 `read_file` 时完全一致。
   第 3 条是这个 Phase 的全部意义：如果它需要改 `runtime/` 或 `session/`，
   说明抽象的位置错了。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.ids import new_session_id
from universal_agent.llm.registry import LlmRegistry, ModelSelection
from universal_agent.llm.retry import RetryPolicy
from universal_agent.policy.permission import DangerLevel, PermissionMode, Policy
from universal_agent.runtime.agent import Agent, AgentConfig
from universal_agent.session.events import SessionEventType, TurnEndReason
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore
from universal_agent.tools.executor import ToolExecutor
from universal_agent.tools.registry import ToolRegistry
from universal_agent.tools.types import ToolContext
from universal_agent.worlds.home.mock import MockSnapshot, build_mock_home_tools

SELECTION = ModelSelection(provider="fake", model="m")
START = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def registry() -> ToolRegistry:
    tools = ToolRegistry()
    tools.extend(build_mock_home_tools())
    return tools


async def run(call_id: str, name: str, args: dict, tools: ToolRegistry):
    executor = ToolExecutor(tools, Policy(mode=PermissionMode.ALLOW), clock=FrozenClock(START))
    return await executor.run(
        tool_call(call_id, name, args), ToolContext(session_id="s", turn=1, step=1)
    )


def tool_call(call_id: str, name: str, args: dict):
    from universal_agent.llm.types import ToolCallBlock

    return ToolCallBlock(id=call_id, name=name, arguments=args)


async def test_act_returns_new_state() -> None:
    tools = registry()
    before = await run("m1", "mock_observe", {}, tools)
    assert isinstance(before.outcome.value, dict)
    assert before.outcome.value["lights"]["living_room"] is False

    after = await run("m2", "mock_set_light", {"room": "living_room", "on": True}, tools)
    assert after.outcome.value["lights"]["living_room"] is True
    # 动作结果本身就是一次完整观察，不需要再调 observe 才知道结果。
    assert set(after.outcome.value) == set(MockSnapshot.model_fields)
    assert "客厅亮" in after.outcome.content


async def test_brightness_above_zero_turns_light_on() -> None:
    tools = registry()
    result = await run("m1", "mock_set_brightness", {"room": "bedroom", "level": 30}, tools)
    assert result.outcome.value["lights"]["bedroom"] is True
    assert result.outcome.value["brightness"]["bedroom"] == 30

    dark = await run("m2", "mock_set_brightness", {"room": "bedroom", "level": 0}, tools)
    assert dark.outcome.value["lights"]["bedroom"] is False


async def test_scene_changes_several_devices_at_once() -> None:
    """一个动作改多台设备是 home 世界的常态，不该让模型连调五次。"""
    tools = registry()
    await run("m1", "mock_set_light", {"room": "bedroom", "on": True}, tools)
    away = await run("m2", "mock_scene", {"name": "away"}, tools)
    assert away.outcome.value["lights"] == {
        "living_room": False,
        "bedroom": False,
        "kitchen": False,
    }
    assert away.outcome.value["door_locked"] is True


def test_lock_is_unrecoverable_and_always_confirmed() -> None:
    tool = next(t for t in build_mock_home_tools() if t.name == "mock_lock_door")
    assert tool.danger is DangerLevel.DESTRUCTIVE
    assert tool.always_confirm is True
    # 归属是 home，不是"mock 世界"：mock 只是 home 的实现，策略要按世界分组。
    assert tool.world == "home"


def test_invalid_room_is_rejected_by_schema() -> None:
    tool = next(t for t in build_mock_home_tools() if t.name == "mock_set_light")
    try:
        tool.args_model.model_validate({"room": "garage", "on": True})
    except ValueError:
        return
    raise AssertionError("不存在的房间必须在参数层被拦，而不是静默不生效")


async def test_same_agent_loop_runs_a_world_task(tmp_path: Path) -> None:
    """Core 零改动的证据：事件序列与调用普通工具一模一样。"""
    clock = FrozenClock(start=START)
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(store, clock, session_id=new_session_id(), cwd=str(tmp_path))

    script = [
        tool_stream([("m1", "mock_observe", {})]),
        tool_stream([("m2", "mock_set_light", {"room": "living_room", "on": True})]),
        text_stream("客厅的灯已经打开了"),
    ]
    llm = LlmRegistry()
    llm.register(FakeLlm(script), name="fake", make_default=SELECTION)

    tools = registry()
    executor = ToolExecutor(tools, Policy(mode=PermissionMode.ALLOW), clock=clock)
    agent = Agent(
        log=log,
        llm=llm,
        executor=executor,
        selection=SELECTION,
        clock=clock,
        config=AgentConfig(max_steps=5, retry=RetryPolicy(max_attempts=1, base_delay=0, max_delay=0)),
    )
    agent.send("把客厅的灯打开")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    types = [e.type for e in log.events if e.type is not SessionEventType.SESSION_CREATED]
    assert types == [
        SessionEventType.USER_MESSAGE,
        SessionEventType.TURN_START,
        SessionEventType.STEP_START,
        SessionEventType.ASSISTANT_MESSAGE,
        SessionEventType.TOOL_CALL,
        SessionEventType.TOOL_START,
        SessionEventType.TOOL_RESULT,
        SessionEventType.STEP_END,
        SessionEventType.STEP_START,
        SessionEventType.ASSISTANT_MESSAGE,
        SessionEventType.TOOL_CALL,
        SessionEventType.TOOL_START,
        SessionEventType.TOOL_RESULT,
        SessionEventType.STEP_END,
        SessionEventType.STEP_START,
        SessionEventType.ASSISTANT_MESSAGE,
        SessionEventType.STEP_END,
        SessionEventType.TURN_END,
    ]
    second = next(
        e
        for e in log.events
        if e.type is SessionEventType.TOOL_RESULT and e.message().tool_call_id == "m2"
    )
    assert second.tool_result_value()["lights"]["living_room"] is True
