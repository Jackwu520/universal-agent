"""上下文裁剪、任务、指标。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fakes.fake_llm import text_stream, tool_stream
from universal_agent.kernel.cancel import CancelCause, CancelToken
from universal_agent.kernel.errors import LlmError
from universal_agent.kernel.events import TypedEventBus
from universal_agent.llm.types import (
    AssistantMessage,
    FinishReason,
    SystemMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from universal_agent.observability.metrics import SessionMetrics
from universal_agent.runtime.context import ContextBuilder, estimate_chars, group_units
from universal_agent.runtime.jobs import EVENT_JOB_FINISHED, JobManager, JobState
from universal_agent.session.events import SessionEvent, SessionEventType


def _user(text: str) -> UserMessage:
    return UserMessage(content=[TextBlock(text=text)])


def _assistant(text: str, call_id: str | None = None) -> AssistantMessage:
    if call_id:
        return AssistantMessage(
            content=[TextBlock(text=text), ToolCallBlock(id=call_id, name="t", arguments={})]
        )
    return AssistantMessage(content=[TextBlock(text=text)])


def _tool_result(call_id: str) -> ToolResultMessage:
    return ToolResultMessage(tool_call_id=call_id, content=[TextBlock(text="r")])


def test_group_units_keeps_tool_pairs_together() -> None:
    units = group_units([_user("a"), _assistant("b", "c1"), _tool_result("c1"), _assistant("c")])
    assert [len(unit) for unit in units] == [1, 2, 1]


def test_context_trimming_never_splits_tool_pairs() -> None:
    system = SystemMessage(content=[TextBlock(text="sys")])
    messages: list[object] = []
    for index in range(6):
        messages.append(_user(f"任务 {index} " + "x" * 200))
        messages.append(_assistant("调用工具", f"c{index}"))
        messages.append(_tool_result(f"c{index}"))
    messages.append(_user("最后一条"))

    builder = ContextBuilder(max_chars=700, min_units=1)
    built = builder.build(system, messages)  # type: ignore[arg-type]

    assert built[0].role == "system"
    assert "已省略" in built[0].text
    # 最后一个 tool 消息前必然是它的 assistant call，否则 provider 会 400。
    for position, message in enumerate(built):
        if isinstance(message, ToolResultMessage):
            assert isinstance(built[position - 1], AssistantMessage)
    assert isinstance(built[-1], UserMessage) and built[-1].text == "最后一条"


def test_estimate_chars_counts_tool_arguments() -> None:
    plain = estimate_chars([_assistant("x")])
    with_call = estimate_chars([_assistant("x", "c1")])
    assert with_call > plain


async def test_jobs_success_failure_cancel() -> None:
    bus = TypedEventBus()
    finished: list[str] = []

    async def record(payload: object) -> None:
        finished.append(type(payload).__name__)

    bus.on(EVENT_JOB_FINISHED, record)
    manager = JobManager(bus=bus)

    async def ok(token: CancelToken) -> str:
        await asyncio.sleep(0)
        return "done"

    async def boom(token: CancelToken) -> str:
        raise LlmError("nope")

    async def forever(token: CancelToken) -> str:
        await token.wait()
        return "stopped"

    job = manager.submit("ok", ok)
    assert (await manager.wait(job.id)).state is JobState.SUCCEEDED

    failed = manager.submit("boom", boom)
    assert (await manager.wait(failed.id)).state is JobState.FAILED

    hanging = manager.submit("hang", forever)
    await asyncio.sleep(0.02)
    assert manager.cancel(hanging.id, CancelCause.USER) is True
    assert (await manager.wait(hanging.id)).state is JobState.CANCELLED
    assert manager.cancel("nope") is False
    assert len(finished) == 3
    await manager.shutdown()


def test_metrics_from_events() -> None:
    events = [
        SessionEvent(seq=0, ts="2026-12-03T00:00:00Z", type=SessionEventType.TURN_START, data={"turn": 1}),
        SessionEvent(seq=1, ts="2026-12-03T00:00:01Z", type=SessionEventType.STEP_START, data={"turn": 1, "step": 1}),
        SessionEvent(
            seq=2,
            ts="2026-12-03T00:00:02Z",
            type=SessionEventType.ASSISTANT_MESSAGE,
            data={
                "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}], "finish": "tool_calls"},
                "usage": {"input_tokens": 10, "output_tokens": 3},
            },
        ),
        SessionEvent(seq=3, ts="2026-12-03T00:00:03Z", type=SessionEventType.TOOL_CALL, data={"tool_call_id": "c1", "name": "x", "turn": 1, "step": 1}),
        SessionEvent(
            seq=4,
            ts="2026-12-03T00:00:04Z",
            type=SessionEventType.TOOL_RESULT,
            data={"message": {"role": "tool", "tool_call_id": "c1", "content": [{"type": "text", "text": "err"}]}, "code": "TOOL_FAILED"},
        ),
        SessionEvent(seq=5, ts="2026-12-03T00:00:05Z", type=SessionEventType.LLM_RETRY, data={"attempt": 1, "delay": 0.1, "code": "X", "message": "m", "turn": 1, "step": 1}),
        SessionEvent(seq=6, ts="2026-12-03T00:00:06Z", type=SessionEventType.TURN_END, data={"turn": 1, "reason": "aborted"}),
    ]
    metrics = SessionMetrics.from_events(events)
    assert metrics.turns_started == 1
    assert metrics.turns_aborted == 1
    assert metrics.tool_calls == 1
    assert metrics.tool_errors == 1
    assert metrics.retries == 1
    assert metrics.usage.input_tokens == 10


async def test_turn_result_reports_max_tokens(tmp_path: Path) -> None:
    from test_agent_loop import Harness  # 复用 loop 测试的装配
    from universal_agent.policy.permission import PermissionMode
    from universal_agent.session.events import TurnEndReason

    harness = Harness(
        tmp_path, [text_stream("cut off", finish=FinishReason.MAX_TOKENS)],
        mode=PermissionMode.ALLOW,
    )
    agent, _, log = await harness.build()
    agent.send("长文")
    result = await agent.run_turn()
    assert result is not None
    assert result.reason is TurnEndReason.MAX_TOKENS
    assert result.interrupted is True
    assert log.events[-1].data["reason"] == TurnEndReason.MAX_TOKENS


async def test_tool_stream_then_text_is_two_steps(tmp_path: Path) -> None:
    from test_agent_loop import Harness
    from universal_agent.policy.permission import PermissionMode

    harness = Harness(
        tmp_path,
        [tool_stream([("c1", "echo", {"text": "a"})]), text_stream("done", usage=Usage(output_tokens=5))],
        mode=PermissionMode.ALLOW,
    )
    agent, _, log = await harness.build()
    agent.send("go")
    result = await agent.run_turn()
    assert result is not None
    assert result.steps == 2
    assert result.usage.output_tokens == 5
    assert SessionEventType.STEP_END in [e.type for e in log.events]
