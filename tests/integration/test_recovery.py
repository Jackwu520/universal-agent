"""崩溃恢复测试：按 §7.3 矩阵逐个现场验证。

这里**不 kill 进程**（那是 Phase 4 出口的慢用例）：直接构造"崩溃后磁盘上应该长什么样"的日志，
瓶颈不在 IO 而在修复规则本身。真 SIGKILL 用例在 test_recovery_sigkill.py 里，用 `slow` 标记。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.repair import (
    TOOL_NOT_STARTED,
    TOOL_OUTCOME_UNKNOWN,
    plan_repair,
    repair,
)
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
)
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import SessionId, new_session_id


@pytest.fixture
def store(tmp_path: Path) -> JsonlStore:
    return JsonlStore(tmp_path / "runs")


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock()


async def crashed_turn(
    store: JsonlStore, clock: FrozenClock, *, start_tool: bool
) -> SessionLog:
    sid: SessionId = new_session_id(clock.now())
    log = await SessionLog.create(store, clock, session_id=sid, title="crash")
    log.user_message("read the file")
    log.turn_start(1)
    log.step_start(1, 1)
    log.assistant_message(
        AssistantMessage(
            content=[ToolCallBlock(id="call_1", name="read_file", arguments={"path": "a.txt"})]
        )
    )
    log.tool_call("call_1", "read_file", {"path": "a.txt"}, turn=1, step=1)
    if start_tool:
        log.tool_start("call_1", turn=1, step=1)
    await log.flush(durable=True)  # 检查点已 fsync，然后进程被杀
    return await SessionLog.load(store, clock, sid)


async def test_open_turn_gets_interrupted_turn_end(store: JsonlStore, clock: FrozenClock) -> None:
    log = await crashed_turn(store, clock, start_tool=False)
    log.tool_result(
        ToolResultMessage(tool_call_id="call_1", content=[TextBlock(text="ok")])
    )  # 手工补上结果，隔离出"turn 未收尾"这一种现场

    actions = plan_repair(log.events)

    types = [action.type for action in actions]
    assert SessionEventType.TOOL_RESULT not in types  # 结果已补齐，不再造假
    assert types[-1] is SessionEventType.TURN_END
    assert actions[-1].data["reason"] == TurnEndReason.INTERRUPTED


async def test_tool_call_without_start_is_reported_not_started(
    store: JsonlStore, clock: FrozenClock
) -> None:
    log = await crashed_turn(store, clock, start_tool=False)

    appended = await repair(log)

    assert [event.type for event in appended] == [
        SessionEventType.TOOL_RESULT,
        SessionEventType.STEP_END,
        SessionEventType.TURN_END,
    ]
    result = appended[0].message()
    assert isinstance(result, ToolResultMessage)
    assert result.is_error is True
    assert appended[0].data["code"] == TOOL_NOT_STARTED
    assert "did not start" in result.text


async def test_tool_started_but_no_result_is_outcome_unknown(
    store: JsonlStore, clock: FrozenClock
) -> None:
    log = await crashed_turn(store, clock, start_tool=True)

    appended = await repair(log)

    assert appended[0].data["code"] == TOOL_OUTCOME_UNKNOWN
    assert "outcome unknown" in appended[0].message().text.lower()


async def test_repair_is_idempotent(store: JsonlStore, clock: FrozenClock) -> None:
    log = await crashed_turn(store, clock, start_tool=True)

    first = await repair(log)
    second = await repair(log)

    assert first
    assert second == []


async def test_repaired_session_reloads_with_paired_tool_result(
    store: JsonlStore, clock: FrozenClock
) -> None:
    log = await crashed_turn(store, clock, start_tool=False)
    await repair(log)

    reloaded = await SessionLog.load(store, clock, log.session_id)
    roles = [message.role for message in reloaded.surface()]

    assert roles == ["user", "assistant", "tool"]
    assert reloaded.events[-1].type is SessionEventType.TURN_END


async def test_open_step_is_closed_before_turn_end(store: JsonlStore, clock: FrozenClock) -> None:
    log = await crashed_turn(store, clock, start_tool=False)
    log.tool_result(ToolResultMessage(tool_call_id="call_1", content=[TextBlock(text="ok")]))

    appended = await repair(log)

    assert [event.type for event in appended] == [
        SessionEventType.STEP_END,
        SessionEventType.TURN_END,
    ]
    assert appended[0].data["finish"] == "interrupted"


async def test_clean_session_produces_no_actions(store: JsonlStore, clock: FrozenClock) -> None:
    log = await crashed_turn(store, clock, start_tool=False)
    log.tool_result(ToolResultMessage(tool_call_id="call_1", content=[TextBlock(text="ok")]))
    log.step_end(1, 1, finish="tool_calls")
    log.turn_end(1, reason=TurnEndReason.COMPLETED)

    assert plan_repair(log.events) == []
