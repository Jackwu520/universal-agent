"""任务与执行证据：`task_id → turn → step → tool event` 这条链必须真的能走通。

这一组测试故意不测"任务系统"——它还不存在。测的是**关联**：把 task_id 记在
`turn/start` 上之后，能不能从一条任务线走到它真正执行过的工具调用。
如果这条链只在报告里成立、代码里走不通，那它就没有价值。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fakes.fake_llm import text_stream, tool_stream
from fakes.loop_harness import Harness
from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.ids import new_session_id
from universal_agent.model.types import ToolResultMessage
from universal_agent.security.permission import PermissionMode
from universal_agent.session.events import (
    SessionEventType,
    TurnEndReason,
)
from universal_agent.session.evidence import (
    evidence_for_task,
    evidence_of_turn,
    turns_of_task,
)
from universal_agent.session.log import SessionLog
from universal_agent.session.store import (
    JsonlStore,
    new_meta,
)


def _turn_start_data(log: SessionLog, turn: int = 1) -> dict[str, object]:
    for event in log.events:
        if event.type is SessionEventType.TURN_START and event.data.get("turn") == turn:
            return dict(event.data)
    raise AssertionError("no turn/start recorded")


async def test_plain_conversation_records_no_task(tmp_path: Path) -> None:
    """普通对话不造 task：键**根本不出现**，不是写成 null。

    写成 null 也能读，但"每条记录都有这个字段"会让"哪些轮属于任务"这个问题
    失去信号——而这正是关联唯一的价值。
    """
    harness = Harness(tmp_path, [text_stream("好")], mode=PermissionMode.ALLOW)
    agent, _fake, log = await harness.build()

    agent.send("随便聊两句")
    await agent.run_turn()

    data = _turn_start_data(log)
    assert "task_id" not in data
    assert data["trigger"] == "user"
    assert evidence_of_turn(log.events, 1).task_id is None


async def test_task_id_reaches_turn_start(tmp_path: Path) -> None:
    harness = Harness(tmp_path, [text_stream("继续")], mode=PermissionMode.ALLOW)
    agent, _fake, log = await harness.build()

    agent.send("继续推进", source="driver", task_id="task-7")
    await agent.run_turn()

    data = _turn_start_data(log)
    assert data["task_id"] == "task-7"
    assert data["trigger"] == "driver"
    assert turns_of_task(log.events, "task-7") == [1]


async def test_trigger_is_derived_not_passed_through(tmp_path: Path) -> None:
    """外部来源不会被记成 driver，也不会被记成 user——它是 external。

    `trigger` 决定"这次执行算谁的账"。若允许调用方直传，一个外部事件就能
    声称自己是运行时发起的续跑，把账挂到别人头上。
    """
    harness = Harness(tmp_path, [text_stream("好")], mode=PermissionMode.ALLOW)
    agent, _fake, log = await harness.build()

    agent.send("[webhook] 磁盘快满了", source="webhook")
    await agent.run_turn()

    assert _turn_start_data(log)["trigger"] == "external"


async def test_ambiguous_task_ids_are_not_guessed(tmp_path: Path) -> None:
    """一轮里混了两个任务的输入时，宁可不记也不猜。

    猜一个会让执行证据挂到错的任务上；挂错的证据比没有证据更危险，
    因为后来者会当真。
    """
    harness = Harness(tmp_path, [text_stream("好")], mode=PermissionMode.ALLOW)
    agent, _fake, log = await harness.build()

    agent.send("任务 A 的事", task_id="task-a")
    agent.send("任务 B 的事", task_id="task-b")
    await agent.run_turn()

    assert "task_id" not in _turn_start_data(log)
    assert evidence_of_turn(log.events, 1).task_id is None


async def test_evidence_chain_reaches_tool_events(tmp_path: Path) -> None:
    """`task_id → turn → step → tool event`：四跳全部走通，且结果对得上号。

    这条链断言的是**可核对**，不是"有个函数没抛异常"：步数、调用名、结果条数
    与 `turn/end` 的结论都必须一致。
    """
    harness = Harness(
        tmp_path,
        [
            tool_stream([("c1", "echo", {"text": "ok"})]),
            text_stream("做完了"),
        ],
        mode=PermissionMode.ALLOW,
    )
    agent, _fake, log = await harness.build()

    agent.send("继续推进", source="driver", task_id="task-9")
    await agent.run_turn()

    turns = evidence_for_task(log.events, "task-9")
    assert len(turns) == 1
    evidence = turns[0]
    assert evidence.turn == 1
    assert evidence.trigger == "driver"
    assert evidence.steps == (1, 2)
    assert [e.data["name"] for e in evidence.tool_calls] == ["echo"]
    assert len(evidence.tool_results) == 1
    assert evidence.end_reason is TurnEndReason.COMPLETED


async def test_other_tasks_are_not_mixed_in(tmp_path: Path) -> None:
    """查一个任务时，不能把别的任务的轮次混进来。"""
    harness = Harness(tmp_path, [text_stream("一"), text_stream("二")], mode=PermissionMode.ALLOW)
    agent, _fake, log = await harness.build()

    agent.send("任务 A", task_id="task-a")
    await agent.run_turn()
    agent.send("任务 B", task_id="task-b")
    await agent.run_turn()

    assert turns_of_task(log.events, "task-a") == [1]
    assert turns_of_task(log.events, "task-b") == [2]
    assert turns_of_task(log.events, "task-missing") == []


async def test_old_log_without_task_fields_still_loads(tmp_path: Path) -> None:
    """旧格式会话日志兼容：没有 task_id / trigger 的 `turn/start` 照样可读。

    这是**向后**兼容的硬要求：历史会话不会因为新字段而打不开。读取端拿到 None，
    语义是"当时的日志还不记这件事"，而不是"这一轮没有任务"。
    """
    clock = FrozenClock()
    store = JsonlStore(tmp_path / "legacy")
    session_id = new_session_id(clock.now())
    await store.create(new_meta(session_id, created=clock.now(), title="老会话"))
    path = store.log_path(session_id)
    legacy = [
        {
            "seq": 0,
            "ts": "2026-12-03T12:00:00+00:00",
            "type": "session/created",
            "data": {"session_id": str(session_id), "cwd": str(tmp_path)},
        },
        {
            "seq": 1,
            "ts": "2026-12-03T12:00:01+00:00",
            "type": "user/message",
            "data": {"message": {"role": "user", "content": [{"type": "text", "text": "老会话"}]}},
        },
        # 旧格式：只有 turn，没有 permission / task_id / trigger。
        {"seq": 2, "ts": "2026-12-03T12:00:02+00:00", "type": "turn/start", "data": {"turn": 1}},
        {
            "seq": 3,
            "ts": "2026-12-03T12:00:03+00:00",
            "type": "turn/end",
            "data": {"turn": 1, "reason": "completed"},
        },
    ]
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in legacy) + "\n",
        encoding="utf-8",
    )

    log = await SessionLog.load(store, clock, session_id)
    evidence = evidence_of_turn(log.events, 1)
    assert evidence.task_id is None
    assert evidence.trigger is None
    assert evidence.end_reason is TurnEndReason.COMPLETED
    # 旧日志不因为出现新字段而掉事件：seq 3 后面就是末尾。
    assert [e.seq for e in log.events] == [0, 1, 2, 3]


async def _trace_log(tmp_path: Path) -> SessionLog:
    clock = FrozenClock()
    return await SessionLog.create(
        JsonlStore(tmp_path), clock, session_id=new_session_id(clock.now())
    )


async def test_result_pairs_are_local_to_the_turn_and_not_positional(tmp_path: Path) -> None:
    log = await _trace_log(tmp_path)
    expected = {}
    for turn, tid in enumerate(("one", None, "two"), 1):
        log.turn_start(turn, task_id=tid)
        first = log.tool_call("same", "read_file", {}, turn=turn, step=1)
        second = log.tool_call("parallel", "shell", {}, turn=turn, step=1)
        b = log.tool_result(ToolResultMessage(tool_call_id="parallel"))
        a = log.tool_result(ToolResultMessage(tool_call_id="same"))
        log.turn_end(turn, TurnEndReason.COMPLETED)
        expected[tid] = [(first.seq, a.seq), (second.seq, b.seq)]
    for tid in ("one", "two"):
        (item,) = evidence_for_task(log.events, tid)
        assert [(c.seq, r.seq) for c, r in item.calls_with_results()] == expected[tid]
        assert [r.seq for r in item.tool_results] == [expected[tid][1][1], expected[tid][0][1]]
    assert evidence_of_turn(log.events, 2).task_id is None


@pytest.mark.parametrize(
    "bad",
    [
        {"turn": True},
        {"step": True},
        {"turn": 2},
        {"step": 2},
        {"call_seq": 1},
        {"call_seq": None},
        {"tool_call_id": "different"},
        {"message": {"tool_call_id": 7}},
        {"message": {"role": "user", "tool_call_id": "same"}},
    ],
)
async def test_result_requires_every_link_and_a_valid_message(tmp_path: Path, bad: dict) -> None:
    log = await _trace_log(tmp_path)
    log.turn_start(1, task_id="one")
    call = log.tool_call("same", "echo", {}, turn=1, step=1)
    result = log.tool_result(ToolResultMessage(tool_call_id="same"))
    events = [*log.events[:-1], result.model_copy(update={"data": {**result.data, **bad}})]
    (item,) = evidence_for_task(events, "one")
    assert list(item.calls_with_results()) == [(call, None)]
    assert item.end_reason is None


async def test_ambiguous_and_repaired_results_cannot_fill_another_task(tmp_path: Path) -> None:
    log = await _trace_log(tmp_path)
    log.turn_start(1, task_id="one")
    first = log.tool_call("late", "echo", {}, turn=1, step=1)
    log.turn_end(1, TurnEndReason.INTERRUPTED)
    log.turn_start(2, task_id="two")
    late = log.tool_call("late", "echo", {}, turn=2, step=1)
    log.tool_result(ToolResultMessage(tool_call_id="late"))  # 可能是上一轮，最近回指不足为证
    repeated = log.tool_call("repeated", "echo", {}, turn=2, step=2)
    log.tool_result(ToolResultMessage(tool_call_id="repeated"))
    log.tool_result(ToolResultMessage(tool_call_id="repeated"))
    a = log.tool_call("alias", "echo", {}, turn=2, step=2)
    b = log.tool_call("alias", "echo", {}, turn=2, step=3)
    log.tool_result(ToolResultMessage(tool_call_id="alias"))
    repair = log.tool_call("repair", "echo", {}, turn=2, step=3)
    log.append(
        SessionEventType.TOOL_RESULT, {"message": {"role": "tool", "tool_call_id": "repair"}}
    )
    log.tool_call("  ", "echo", {}, turn=2, step=3)
    log.tool_result(ToolResultMessage(tool_call_id="  "))
    cut = log.tool_call("cut", "echo", {}, turn=2, step=4)
    log.append(SessionEventType.TURN_START, {"turn": True, "task_id": "two"})
    log.tool_result(ToolResultMessage(tool_call_id="cut"))
    assert turns_of_task(log.events, "two") == [2]
    assert list(evidence_of_turn(log.events, 1).calls_with_results()) == [(first, None)]
    (item,) = evidence_for_task(log.events, "two")
    assert item.tool_calls == (late, repeated, a, b, repair, cut)
    assert item.tool_results == () and item.end_reason is None
    log.turn_start(1, task_id="two")
    assert turns_of_task(log.events, "one") == []
    assert turns_of_task(log.events, "two") == [2]
    assert evidence_of_turn(log.events, 1).tool_calls == ()


@pytest.mark.parametrize("late_call", [False, True])
async def test_explicit_cross_boundary_duplicate_vetoes_earlier_pair(
    tmp_path: Path, late_call: bool
) -> None:
    log = await _trace_log(tmp_path)
    log.turn_start(1, task_id="one")
    call = log.tool_call("x", "echo", {}, turn=1, step=1)
    log.tool_result(ToolResultMessage(tool_call_id="x"))
    log.turn_end(1, TurnEndReason.COMPLETED)
    log.turn_start(2, task_id="two")
    if late_call:
        log.tool_call("x", "echo", {}, turn=1, step=1)
    else:
        log.append(
            SessionEventType.TOOL_RESULT,
            {
                "turn": 1,
                "step": 1,
                "message": {"role": "tool", "tool_call_id": "x", "is_error": True},
            },
        )
    assert list(evidence_of_turn(log.events, 1).calls_with_results()) == [(call, None)]
    assert evidence_of_turn(log.events, 2).tool_calls == ()


@pytest.mark.parametrize("reverse", [False, True])
async def test_duplicate_turn_end_is_not_a_trustworthy_boundary(
    tmp_path: Path, reverse: bool
) -> None:
    log = await _trace_log(tmp_path)
    log.turn_start(1, task_id="one")
    endings = [TurnEndReason.ERROR, TurnEndReason.COMPLETED]
    for reason in reversed(endings) if reverse else endings:
        log.turn_end(1, reason)
    log.turn_start(2, task_id="one")
    assert turns_of_task(log.events, "one") == [2]
    assert evidence_of_turn(log.events, 1).end_reason is None
    assert [e.turn for e in evidence_for_task(log.events, "one")] == [2]


async def test_formal_trace_does_not_claim_same_id_legacy_goal(tmp_path: Path) -> None:
    log = await _trace_log(tmp_path)
    log.append(SessionEventType.GOAL_CHANGE, {"operation": "create", "goal": {"id": "g1"}})
    log.turn_start(1, task_id="g1", trigger="driver")
    assert turns_of_task(log.events, "g1") == [1]
    assert turns_of_task(log.events, "g1", formal=True) == []
    assert evidence_for_task(log.events, "g1", formal=True) == []
