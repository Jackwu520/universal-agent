"""任务与执行证据：`task_id → turn → step → tool event` 这条链必须真的能走通。

这一组测试故意不测"任务系统"——它还不存在。测的是**关联**：把 task_id 记在
`turn/start` 上之后，能不能从一条任务线走到它真正执行过的工具调用。
如果这条链只在报告里成立、代码里走不通，那它就没有价值。
"""

from __future__ import annotations

import json
from pathlib import Path

from fakes.fake_llm import text_stream, tool_stream
from fakes.loop_harness import Harness
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.context.session.evidence import (
    evidence_for_task,
    evidence_of_turn,
    turns_of_task,
)
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore, new_meta
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.security.policy.permission import PermissionMode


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
