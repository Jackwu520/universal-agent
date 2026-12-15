"""Session 事实层测试：写入、重放、surface 遮蔽、断裂恢复。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from universal_agent.agent.context.session.events import (
    SessionEventType,
    SurfaceReplace,
    TurnEndReason,
)
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.projection import default_registry
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.context.session.surface import fold_surface, fold_surface_detailed
from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    TextBlock,
    ToolResultMessage,
    Usage,
)
from universal_agent.agent.kernel.exceptions.errors import ErrorCode, SessionError
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import SessionId, new_session_id


@pytest.fixture
def store(tmp_path: Path) -> JsonlStore:
    return JsonlStore(tmp_path / "runs")


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock()


async def make_session(store: JsonlStore, clock: FrozenClock, sid: SessionId) -> SessionLog:
    return await SessionLog.create(store, clock, session_id=sid, title="demo", cwd="/work")


async def test_create_starts_with_session_created_event(
    store: JsonlStore, clock: FrozenClock
) -> None:
    sid = new_session_id(clock.now())
    log = await make_session(store, clock, sid)

    assert [event.type for event in log.events] == [SessionEventType.SESSION_CREATED]
    assert log.events[0].seq == 0
    assert log.events[0].ts.tzinfo is not None


async def test_append_assigns_continuous_seq(store: JsonlStore, clock: FrozenClock) -> None:
    sid = new_session_id(clock.now())
    log = await make_session(store, clock, sid)

    log.user_message("hello")
    log.assistant_message(
        AssistantMessage(content=[TextBlock(text="hi")]), usage=Usage(input_tokens=5)
    )

    assert [event.seq for event in log.events] == [0, 1, 2]
    assert [message.role for message in log.surface()] == ["user", "assistant"]


async def test_reload_replays_identical_surface(store: JsonlStore, clock: FrozenClock) -> None:
    sid = new_session_id(clock.now())
    log = await make_session(store, clock, sid)
    log.user_message("hello")
    log.tool_result(ToolResultMessage(tool_call_id="c1", content=[TextBlock(text="file content")]))
    await log.flush(durable=True)

    reloaded = await SessionLog.load(store, clock, sid)

    assert [event.type for event in reloaded.events] == [event.type for event in log.events]
    assert [message.role for message in reloaded.surface()] == ["user", "tool"]
    assert reloaded.next_seq == log.next_seq
    assert reloaded.meta.title == "demo"


async def test_torn_tail_is_truncated_not_fatal(store: JsonlStore, clock: FrozenClock) -> None:
    """进程在写最后一行时被 kill —— 这是正常形态，必须能恢复。"""
    sid = new_session_id(clock.now())
    log = await make_session(store, clock, sid)
    log.user_message("hello")
    await log.flush(durable=True)

    path = store.log_path(sid)
    good_size = path.stat().st_size
    path.write_bytes(path.read_bytes() + b'{"seq":2,"ts":"2026-01-01T00:00:00Z","type":"user/mes')

    reloaded = await SessionLog.load(store, clock, sid)

    assert len(reloaded.events) == 2  # created + user
    assert path.stat().st_size == good_size  # 物理截断，不是只忽略


async def test_middle_corruption_is_rejected(store: JsonlStore, clock: FrozenClock) -> None:
    sid = new_session_id(clock.now())
    log = await make_session(store, clock, sid)
    log.user_message("hello")
    log.user_message("world")
    await log.flush(durable=True)

    path = store.log_path(sid)
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(lines[0] + b'{"broken\n' + lines[2])

    with pytest.raises(SessionError) as excinfo:
        await SessionLog.load(store, clock, sid)

    assert excinfo.value.code is ErrorCode.SESSION_CORRUPT


async def test_unknown_event_type_fails_closed_without_truncation(
    store: JsonlStore, clock: FrozenClock
) -> None:
    """未知类型是版本问题，不是断电。绝不能像 torn tail 那样把文件截掉。"""
    sid = new_session_id(clock.now())
    await make_session(store, clock, sid)
    path = store.log_path(sid)

    future = {
        "seq": 1,
        "ts": "2026-01-01T00:00:00Z",
        "type": "future/event",
        "data": {},
    }
    path.write_bytes(path.read_bytes() + (json.dumps(future) + "\n").encode())
    size_before = path.stat().st_size

    with pytest.raises(SessionError):
        await SessionLog.load(store, clock, sid)

    assert path.stat().st_size == size_before


async def test_sequence_gap_is_rejected(store: JsonlStore, clock: FrozenClock) -> None:
    sid = new_session_id(clock.now())
    await make_session(store, clock, sid)
    path = store.log_path(sid)
    gap = {"seq": 5, "ts": "2026-01-01T00:00:00Z", "type": "user/message", "data": {}}
    path.write_bytes(path.read_bytes() + (json.dumps(gap) + "\n").encode())

    with pytest.raises(SessionError) as excinfo:
        await SessionLog.load(store, clock, sid)

    assert excinfo.value.code is ErrorCode.SESSION_SEQ_GAP


async def test_surface_replace_shadows_but_keeps_events(
    store: JsonlStore, clock: FrozenClock
) -> None:
    sid = new_session_id(clock.now())
    log = await make_session(store, clock, sid)
    first = log.user_message("long conversation")
    second = log.assistant_message(AssistantMessage(content=[TextBlock(text="long answer")]))

    summary = log.user_message("summary of the above")
    # 最后一条把自己前面的两条遮蔽掉
    summary_event = log.append(
        SessionEventType.USER_MESSAGE,
        {"message": {"role": "user", "content": [{"type": "text", "text": "compacted"}]}},
        surface=SurfaceReplace(start_seq=first.seq, end_seq=summary.seq - 1),
    )

    folded = fold_surface_detailed(log.events)

    # 代替者出现在**区间起点**，不是它自己的 seq 处：真实压缩里摘要总是写在日志末尾，
    # 但它在语义上属于被它取代的那段历史的开头。按自身 seq 排会把顺序倒过来——
    # 模型会先读"最近发生的事"，再读"更早的摘要"，而这不报错。
    assert [message.text for message in folded.messages] == [
        "compacted",
        "summary of the above",
    ]
    assert folded.shadowed_seqs == frozenset({first.seq, second.seq})
    # 事件仍在日志里（可追溯），只是不进 prompt
    assert len(log.events) == 5
    assert summary_event.seq == 4


async def test_invalid_replace_range_is_rejected(store: JsonlStore, clock: FrozenClock) -> None:
    sid = new_session_id(clock.now())
    log = await make_session(store, clock, sid)
    log.user_message("hi")
    log.append(
        SessionEventType.USER_MESSAGE,
        {"message": {"role": "user", "content": [{"type": "text", "text": "bad"}]}},
        surface=SurfaceReplace(start_seq=10, end_seq=12),
    )

    with pytest.raises(SessionError):
        fold_surface(log.events)


async def test_projections_are_derived_from_events(store: JsonlStore, clock: FrozenClock) -> None:
    sid = new_session_id(clock.now())
    log = await make_session(store, clock, sid)
    log.user_message("make a plan")
    log.turn_start(1)
    log.assistant_message(
        AssistantMessage(content=[TextBlock(text="done")]),
        usage=Usage(input_tokens=7, output_tokens=3),
        model="m1",
    )
    log.turn_end(1, reason=TurnEndReason.COMPLETED)

    registry = default_registry()
    values = registry.compute_all(log.events)

    assert values["title"] == "demo"
    assert values["status"] == "idle"
    assert values["message_count"] == 2
    assert values["last_turn"] == 1
    assert values["usage"]["input_tokens"] == 7
    assert values["model"] == "m1"
    assert values["preview"] == "make a plan"


async def test_list_meta_returns_newest_first(store: JsonlStore, clock: FrozenClock) -> None:
    older = new_session_id(clock.now())
    await make_session(store, clock, older)
    clock.advance(60)
    newer = new_session_id(clock.now())
    await make_session(store, clock, newer)

    metas = await store.list_meta()

    assert next(meta.session_id for meta in metas) == str(newer)


async def test_turn_start_records_permission_only_when_given(
    store: JsonlStore, clock: FrozenClock
) -> None:
    """档位是可审计的事实：给了就落盘，没给（旧调用 / 旧日志）就不写这个字段。"""
    log = await make_session(store, clock, new_session_id(clock.now()))
    log.turn_start(1)
    log.turn_start(2, permission="ask")

    starts = [event for event in log.events if event.type is SessionEventType.TURN_START]
    assert "permission" not in starts[0].data
    assert starts[1].data["permission"] == "ask"
