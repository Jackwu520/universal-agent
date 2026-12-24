"""P1-B 结构化提问等待表 `QuestionBroker`（进程内 future + resolve）。

覆盖正常问答、超时、取消清理、未知/重复/长度不符 resolve、按会话列出待答问题、
通知事件与旁路失败不影响问答本身。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from universal_agent.bootstrap.question_wiring import (
    EVENT_QUESTION_ANSWERED,
    EVENT_QUESTION_ASKED,
    QuestionBroker,
)

QUESTION: list[dict[str, Any]] = [
    {
        "question": "选哪个方案？",
        "header": "方案",
        "options": [
            {"label": "选项 A", "description": "更快"},
            {"label": "选项 B", "description": "更稳"},
        ],
        "multi_select": False,
    }
]


async def _wait_pending(broker: QuestionBroker, session_id: str, count: int = 1) -> None:
    for _ in range(200):
        if len(broker.pending(session_id)) >= count:
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"broker never became pending for {session_id}")


async def test_ask_resolved_returns_answers_and_cleans_pending() -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    broker = QuestionBroker(emit=lambda event_type, data: events.append((event_type, data)))
    task = asyncio.create_task(
        broker.ask(session_id="s1", tool_call_id="call_1", questions=QUESTION, timeout_s=5.0)
    )
    await _wait_pending(broker, "s1")
    pending = broker.pending("s1")
    assert len(pending) == 1
    record = pending[0]
    question_id = record["question_id"]
    assert question_id.startswith("q_")
    assert record["session_id"] == "s1"
    assert record["tool_call_id"] == "call_1"
    assert record["questions"] == QUESTION
    assert record["created_at"] and record["timeout_at"]

    assert broker.resolve(question_id, ["选项 A"]) is True
    result = await task
    assert result == {"answered": True, "timed_out": False, "answers": ["选项 A"]}
    assert broker.pending("s1") == []
    assert broker.pending_meta(question_id) is None
    assert broker.closed_session(question_id) == "s1"
    assert [event_type for event_type, _ in events] == [
        EVENT_QUESTION_ASKED,
        EVENT_QUESTION_ANSWERED,
    ]
    assert events[0][1]["question_id"] == question_id
    assert events[1][1]["answered"] is True
    assert events[1][1]["answers"] == ["选项 A"]
    # 已回答的问题不能再次 resolve（不唤醒任何人）。
    assert broker.resolve(question_id, ["选项 B"]) is False


async def test_ask_timeout_returns_timed_out_and_never_fakes_answers() -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    broker = QuestionBroker(emit=lambda event_type, data: events.append((event_type, data)))
    result = await broker.ask(
        session_id="s1", tool_call_id="call_t", questions=QUESTION, timeout_s=0.01
    )
    assert result == {"answered": False, "timed_out": True, "answers": []}
    assert broker.pending("s1") == []
    question_id = events[0][1]["question_id"]
    assert broker.pending_meta(question_id) is None
    assert broker.closed_session(question_id) == "s1"
    assert broker.resolve(question_id, ["选项 A"]) is False
    assert [event_type for event_type, _ in events] == [
        EVENT_QUESTION_ASKED,
        EVENT_QUESTION_ANSWERED,
    ]
    answered = events[1][1]
    assert answered["answered"] is False
    assert answered["timed_out"] is True
    assert answered["answers"] == []


async def test_resolve_rejects_unknown_and_wrong_length_without_waking() -> None:
    broker = QuestionBroker()
    assert broker.resolve("q_unknown", []) is False
    assert broker.resolve("q_unknown", ["x"]) is False
    assert broker.pending_meta("q_unknown") is None
    questions = [
        {"question": "第一题", "header": "", "options": [], "multi_select": False},
        {"question": "第二题", "header": "", "options": [], "multi_select": False},
    ]
    task = asyncio.create_task(
        broker.ask(session_id="s1", tool_call_id="c", questions=questions, timeout_s=5.0)
    )
    await _wait_pending(broker, "s1")
    question_id = broker.pending("s1")[0]["question_id"]
    assert broker.resolve(question_id, ["只有一个"]) is False
    assert broker.resolve(question_id, []) is False
    assert len(broker.pending("s1")) == 1
    assert not task.done()
    assert broker.resolve(question_id, ["一", "二"]) is True
    assert await task == {"answered": True, "timed_out": False, "answers": ["一", "二"]}
    assert broker.resolve(question_id, ["一", "二"]) is False


async def test_pending_is_scoped_by_session_and_ordered() -> None:
    broker = QuestionBroker()
    first = asyncio.create_task(
        broker.ask(session_id="s1", tool_call_id="c1", questions=QUESTION, timeout_s=5.0)
    )
    second = asyncio.create_task(
        broker.ask(session_id="s2", tool_call_id="c2", questions=QUESTION, timeout_s=5.0)
    )
    await _wait_pending(broker, "s1")
    await _wait_pending(broker, "s2")
    s1_ids = [item["question_id"] for item in broker.pending("s1")]
    s2_ids = [item["question_id"] for item in broker.pending("s2")]
    assert len(s1_ids) == 1 and len(s2_ids) == 1
    assert s1_ids[0] != s2_ids[0]
    assert broker.pending("s3") == []
    assert broker.resolve(s1_ids[0], ["A"]) is True
    assert broker.pending("s1") == []
    assert len(broker.pending("s2")) == 1
    assert await first == {"answered": True, "timed_out": False, "answers": ["A"]}
    assert not second.done()
    assert broker.resolve(s2_ids[0], ["B"]) is True
    assert await second == {"answered": True, "timed_out": False, "answers": ["B"]}


async def test_cancel_session_cleans_up_without_producing_answers() -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    broker = QuestionBroker(emit=lambda event_type, data: events.append((event_type, data)))
    task = asyncio.create_task(
        broker.ask(session_id="s1", tool_call_id="c", questions=QUESTION, timeout_s=5.0)
    )
    await _wait_pending(broker, "s1")
    question_id = broker.pending("s1")[0]["question_id"]
    broker.cancel_session("s1")
    with pytest.raises(asyncio.CancelledError):
        await task
    assert broker.pending("s1") == []
    assert broker.pending_meta(question_id) is None
    assert broker.closed_session(question_id) == "s1"
    assert broker.resolve(question_id, ["选项 A"]) is False
    assert events[-1][0] == EVENT_QUESTION_ANSWERED
    assert events[-1][1]["answered"] is False
    assert events[-1][1]["cancelled"] is True
    assert events[-1][1]["answers"] == []
    # 清理不存在的会话是安全 no-op。
    broker.cancel_session("missing")


async def test_emit_failure_does_not_break_ask_or_resolve() -> None:
    def broken_emit(event_type: str, data: dict[str, Any]) -> None:
        raise RuntimeError("push channel down")

    broker = QuestionBroker(emit=broken_emit)
    task = asyncio.create_task(
        broker.ask(session_id="s1", tool_call_id="c", questions=QUESTION, timeout_s=5.0)
    )
    await _wait_pending(broker, "s1")
    question_id = broker.pending("s1")[0]["question_id"]
    assert broker.resolve(question_id, ["选项 B"]) is True
    assert await task == {"answered": True, "timed_out": False, "answers": ["选项 B"]}
    assert broker.pending("s1") == []
    # 超时路径同样不因 emit 抛错而改变 fail-closed 结果。
    result = await broker.ask(
        session_id="s2", tool_call_id="c2", questions=QUESTION, timeout_s=0.01
    )
    assert result == {"answered": False, "timed_out": True, "answers": []}
    assert broker.pending("s2") == []
