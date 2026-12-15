"""Home World 的契约测试：Entity / Capability / Action / ActionResult。

这一组用例守的是"上层决策"与"底层执行"之间那条线：

1. **寻址靠实体，不靠房间**——同一个房间的两盏灯必须能分别控制；
2. **动作结果要能区分四种坏消息**（失败 / 离线 / 未命中），因为它们的下一步不同；
3. **同一个 Agent Loop 直接跑得动**——事件序列与调用 `read_file` 时逐条一致。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.contracts.types import ToolCallBlock
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.intelligence.routing.retry import RetryPolicy
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentConfig
from universal_agent.extensions.capabilities.contracts.types import (
    ActionStatus,
    ToolContext,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.extensions.worlds.home.caps import build_home_tools
from universal_agent.extensions.worlds.home.mock import MockHomeStore
from universal_agent.extensions.worlds.home.model import EntityType, HomeSnapshot
from universal_agent.security.policy.permission import DangerLevel, PermissionMode, Policy

SELECTION = ModelSelection(provider="fake", model="m")
START = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def harness() -> tuple[ToolRegistry, MockHomeStore]:
    store = MockHomeStore()
    registry = ToolRegistry()
    registry.extend(build_home_tools(store, simulated=True))
    return registry, store


async def run(registry: ToolRegistry, name: str, args: dict) -> ToolOutcome:
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=FrozenClock(START))
    result = await executor.run(
        ToolCallBlock(id=f"c_{name}", name=name, arguments=args),
        ToolContext(session_id="s", turn=1, step=1),
    )
    return result.outcome


# —— Entity：房间不是身份 ——


async def test_observe_lists_entities_with_room_as_metadata() -> None:
    registry, _ = harness()
    outcome = await run(registry, "home_observe", {})
    snapshot = HomeSnapshot.model_validate(outcome.value)

    assert len(snapshot.entities) == 6
    light = snapshot.find("light.living_room_main")
    assert light is not None
    # 房间在 metadata 里，不是 id 的一部分，也不是参数名。
    assert light.metadata["room"] == "living_room"
    assert light.type is EntityType.LIGHT
    assert light.state.power == "off"


async def test_two_lights_in_one_room_are_independent() -> None:
    """旧模型把房间当主键时，这一条根本写不出来：客厅的第二盏灯无处安放。"""
    registry, store = harness()

    await run(registry, "home_light_turn_on", {"target": "light.living_room_main"})
    snapshot = store.observe()

    main = snapshot.find("light.living_room_main")
    strip = snapshot.find("light.living_room_strip")
    assert main is not None and strip is not None
    assert main.state.power == "on"
    assert strip.state.power == "off"
    assert main.metadata["room"] == strip.metadata["room"] == "living_room"


async def test_action_returns_observed_state() -> None:
    """ "成功"不能只是后端的自述：必须带回动作后的实际状态。"""
    registry, _ = harness()
    outcome = await run(
        registry, "home_light_set_brightness", {"target": "light.bedroom_main", "level": 25}
    )

    assert outcome.is_error is False
    action = outcome.action
    assert action is not None
    assert action.status is ActionStatus.SUCCEEDED
    assert action.target == "light.bedroom_main"
    assert action.observed == {"power": "on", "brightness": 25, "available": True}
    # 模型能从 content 里直接读到结构化状态，不必猜自然语言。
    assert "brightness=25" in outcome.content


# —— 三种坏消息 ——


async def test_unknown_entity_is_failed_with_hint() -> None:
    registry, _ = harness()
    outcome = await run(registry, "home_light_turn_on", {"target": "light.garage"})

    assert outcome.is_error is True
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.FAILED
    # 错误里要给出可用实体：模型下一步能自己纠正，而不是重试同一个错 id。
    assert "light.living_room_main" in outcome.content


async def test_wrong_entity_type_is_rejected() -> None:
    """给锁调调亮度必须被拒，而不是把 brightness 悄悄塞进锁里。"""
    registry, _ = harness()
    outcome = await run(
        registry, "home_light_set_brightness", {"target": "lock.front_door", "level": 50}
    )

    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.FAILED
    assert "lock" in outcome.content


async def test_offline_device_is_unreachable_not_failed() -> None:
    """离线与失败必须分开：前者等一等再试，后者重试没用。"""
    registry, store = harness()
    store.inject("light.kitchen_main", "offline")

    outcome = await run(registry, "home_light_turn_on", {"target": "light.kitchen_main"})

    assert outcome.is_error is True
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.UNREACHABLE
    assert "离线" in outcome.content


async def test_command_accepted_but_no_effect_is_mismatch() -> None:
    """门锁卡住：命令成功、设备回应了，但状态没变。

    这是最危险的一种：如果只报"失败"，模型会重发；如果报"成功"，用户以为门开了。
    必须让它知道"再发也没用"。
    """
    registry, store = harness()
    store.inject("lock.front_door", "stuck")

    outcome = await run(registry, "home_lock_unlock", {"target": "lock.front_door"})

    assert outcome.is_error is True
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.MISMATCH
    assert "重发同样的命令不会有用" in outcome.content
    # 门确实还锁着——这是观察到的结果，不是猜的。
    assert outcome.action.observed == {"locked": True, "available": True}


# —— 能力边界 ——


def test_unlock_is_destructive_and_always_confirmed() -> None:
    registry, _ = harness()
    unlock = registry.require("home_lock_unlock")
    lock = registry.require("home_lock_lock")
    assert unlock.danger is DangerLevel.DESTRUCTIVE
    assert unlock.always_confirm is True
    # 上锁是安全方向，不需要每次确认。
    assert lock.always_confirm is False


def test_capabilities_declare_target_type() -> None:
    """工具声明作用于哪类实体，才能在做之前拦住"用调亮度的工具去开锁"。"""
    registry, _ = harness()
    assert registry.require("home_light_turn_on").target_type == "light"
    assert registry.require("home_lock_unlock").target_type == "lock"
    assert registry.require("home_observe").target_type is None
    assert registry.require("home_light_turn_on").world == "home"


async def test_scene_changes_several_entities() -> None:
    registry, _ = harness()
    await run(registry, "home_light_turn_on", {"target": "light.bedroom_main"})
    outcome = await run(registry, "home_scene", {"name": "away"})

    snapshot = HomeSnapshot.model_validate(outcome.value)
    lights = [e for e in snapshot.entities if e.type is EntityType.LIGHT]
    assert all(e.state.power == "off" for e in lights)
    front_door = snapshot.find("lock.front_door")
    assert front_door is not None and front_door.state.locked is True
    assert outcome.is_error is False


# —— 同一个 Loop ——


async def test_same_agent_loop_runs_a_home_task(tmp_path: Path) -> None:
    """Core 零改动的证据：事件序列与调用普通工具一模一样。"""
    clock = FrozenClock(start=START)
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(store, clock, session_id=new_session_id(), cwd=str(tmp_path))

    script = [
        tool_stream([("h1", "home_observe", {})]),
        tool_stream(
            [
                (
                    "h2",
                    "home_light_set_brightness",
                    {"target": "light.living_room_main", "level": 50},
                )
            ]
        ),
        text_stream("客厅主灯已调到 50%"),
    ]
    llm = LlmRegistry()
    llm.register(FakeLlm(script), name="fake", make_default=SELECTION)

    registry, _ = harness()
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=clock)
    agent = Agent(
        log=log,
        llm=llm,
        executor=executor,
        selection=SELECTION,
        clock=clock,
        config=AgentConfig(
            max_steps=6,
            retry=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0),
        ),
    )
    agent.send("把客厅主灯调到 50%")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    # SYSTEM_MESSAGE 滤掉：它由 `Agent._admit_system` 在第一次组装 context 时写入，
    # 位置（第一个 step/start 之后）与"变了才写"的时机由 tests/test_agent_loop.py
    # 专门盯着。这个用例要看的是工具往返的事件顺序。
    types = [
        e.type
        for e in log.events
        if e.type not in {SessionEventType.SESSION_CREATED, SessionEventType.SYSTEM_MESSAGE}
    ]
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
    # action 落盘：刷新页面之后仍然知道"这一步到底生效没有"。
    second = next(
        e
        for e in log.events
        if e.type is SessionEventType.TOOL_RESULT and e.message().tool_call_id == "h2"
    )
    action = second.data["action"]
    assert isinstance(action, dict)
    assert action["status"] == "succeeded"
    assert action["observed"]["brightness"] == 50


async def test_missing_entity_error_mentions_alternatives() -> None:
    """错误文案必须能指导下一步。只写 "unknown entity" 会让模型重试同一个 id。"""
    store = MockHomeStore()
    with pytest.raises(Exception) as info:
        await store.turn_on("light.nope")
    assert "light.living_room_main" in str(info.value)
