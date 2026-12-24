"""会话互访工具（session_list / read / search / history / send）单元测试。

边界（2026-12-24 已拍板）：
- 仅同工作区（规范化 cwd 相等）；跨工作区一律 TOOL_DENIED；当前会话无 cwd 时 fail-closed。
- 防路径穿越：先 `list_meta()` 精确匹配，再按 meta 里的 session_id 调 `store.load()`；
  用户输入的 `../../etc` 只会在 list_meta 里找不到 → TOOL_NOT_FOUND，绝不触发 load。
- `session_send` 静态 DESTRUCTIVE；给自己/只读子会话/跨工作区/无回调均拒绝。
- 子代理禁用全部 `session_*`。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.errors import ErrorCode, SessionError
from universal_agent.kernel.ids import SessionId
from universal_agent.model.types import (
    AssistantMessage,
    TextBlock,
    ToolResultMessage,
)
from universal_agent.security.permission import DangerLevel
from universal_agent.session.events import (
    SessionEvent,
    TurnEndReason,
)
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore, SessionMeta
from universal_agent.session.tools import build_session_tools
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome

T0 = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
SESSION = "s_cur"
PEER = "s_peer"
CHILD = "s_child"
CROSS = "s_cross"
SESSION_TOOLS = (
    "session_list",
    "session_read",
    "session_search",
    "session_history",
    "session_send",
)


def _meta(
    sid: str,
    *,
    cwd: str | None,
    parent: str | None = None,
    readonly: bool = False,
    created: datetime | None = None,
    title: str | None = None,
) -> SessionMeta:
    return SessionMeta(
        session_id=sid,
        title=title or f"title-{sid}",
        created=created or T0,
        cwd=cwd,
        parent_session=parent,
        readonly=readonly,
    )


class FakeStore:
    """内存会话存储替身；记录 load 调用以证明路径穿越输入不会触达 store.load。"""

    def __init__(
        self,
        metas: list[SessionMeta],
        events: dict[str, list[SessionEvent]] | None = None,
    ) -> None:
        self.metas = list(metas)
        self.events = dict(events or {})
        self.load_calls: list[str] = []
        self.read_meta_calls: list[str] = []

    async def list_meta(self) -> list[SessionMeta]:
        return list(self.metas)

    async def read_meta(self, session_id: SessionId) -> SessionMeta:
        key = str(session_id)
        self.read_meta_calls.append(key)
        for meta in self.metas:
            if meta.session_id == key:
                return meta
        raise SessionError(f"session not found: {key}", code=ErrorCode.SESSION_NOT_FOUND)

    async def load(self, session_id: SessionId) -> list[SessionEvent]:
        key = str(session_id)
        self.load_calls.append(key)
        if key not in self.events:
            raise SessionError(f"session not found: {key}", code=ErrorCode.SESSION_NOT_FOUND)
        return list(self.events[key])


class FakeSend:
    def __init__(self, response: dict[str, Any] | None = None) -> None:
        self.response = response or {
            "ok": True,
            "session_id": PEER,
            "reason": "completed",
            "text": "收到",
        }
        self.calls: list[tuple[str, str, str]] = []

    async def __call__(
        self, target_session: str, text: str, *, from_session: str
    ) -> dict[str, Any]:
        self.calls.append((target_session, text, from_session))
        return dict(self.response)


async def _events(tmp_path: Path, sid: str, ops: list[tuple[Any, ...]]) -> list[SessionEvent]:
    store = JsonlStore(tmp_path / f"sessions_{sid}")
    clock = FrozenClock()
    log = await SessionLog.create(store, clock, session_id=SessionId(sid), title=sid, cwd="C:/ws")
    for op in ops:
        kind = op[0]
        if kind == "user":
            log.user_message(op[1])
        elif kind == "assistant":
            log.assistant_message(AssistantMessage(content=[TextBlock(text=op[1])]))
        elif kind == "turn_start":
            log.turn_start(op[1], permission="allow")
        elif kind == "turn_end":
            log.turn_end(op[1], TurnEndReason.COMPLETED)
        elif kind == "step_start":
            log.step_start(op[1], op[2])
        elif kind == "step_end":
            log.step_end(op[1], op[2], finish="tool_calls")
        elif kind == "tool_call":
            log.tool_call("c1", "read_file", {"path": "a.txt"}, turn=1, step=1)
        elif kind == "tool_result":
            code = op[2] if len(op) > 2 else None
            log.tool_result(
                ToolResultMessage(tool_call_id="c1", content=[TextBlock(text=op[1])]),
                code=code,
            )
        else:  # pragma: no cover - 测试数据写错时立即暴露
            raise AssertionError(f"unknown op {kind!r}")
    return list(log.events)


def _ws(tmp_path: Path) -> tuple[str, str]:
    return str(tmp_path / "ws_a"), str(tmp_path / "ws_b")


def _store(
    tmp_path: Path,
    events: dict[str, list[SessionEvent]] | None = None,
    *,
    cur_cwd: str | None = None,
    extra_metas: list[SessionMeta] | None = None,
) -> FakeStore:
    ws_a, ws_b = _ws(tmp_path)
    metas = [
        _meta(SESSION, cwd=ws_a if cur_cwd is None else cur_cwd, created=T0),
        _meta(PEER, cwd=ws_a, created=T0 - timedelta(minutes=1)),
        _meta(CHILD, cwd=ws_a, parent=PEER, readonly=True, created=T0 - timedelta(minutes=2)),
        _meta(CROSS, cwd=ws_b, created=T0 - timedelta(minutes=3)),
    ]
    if extra_metas:
        metas.extend(extra_metas)
    return FakeStore(metas, events)


def _ctx(session_id: str = SESSION, **services: Any) -> ToolContext:
    return ToolContext(session_id=session_id, turn=1, step=1, services=services)


def _defs() -> dict[str, ToolDefinition]:
    return {definition.name: definition for definition in build_session_tools()}


async def _call(name: str, ctx: ToolContext, payload: dict[str, Any] | None = None) -> ToolOutcome:
    definition = _defs()[name]
    args = definition.args_model.model_validate(payload or {})
    outcome: ToolOutcome = await definition.handler(ctx, args)
    return outcome


# —— 1. 注册与元数据 ——


def test_session_tools_registry_metadata() -> None:
    definitions = build_session_tools()
    by_name = {d.name: d for d in definitions}
    assert set(by_name) == set(SESSION_TOOLS)
    for definition in definitions:
        assert definition.category == "session"
        assert definition.always_visible is False
    send = by_name["session_send"]
    assert send.danger is DangerLevel.DESTRUCTIVE
    assert send.danger_when is None
    assert send.concurrency_safe is False
    assert send.timeout_s == 1800.0
    for name in ("session_list", "session_read", "session_search", "session_history"):
        assert by_name[name].danger is DangerLevel.READ
        assert by_name[name].concurrency_safe is True


# —— 2. session_list ——


async def test_session_list_only_same_workspace_without_subagents(
    tmp_path: Path,
) -> None:
    events = {PEER: await _events(tmp_path, PEER, [("user", "SECRET BODY 正文")])}
    store = _store(tmp_path, events)
    outcome = await _call("session_list", _ctx(session_store=store))

    assert not outcome.is_error, outcome.content
    value = outcome.value
    assert isinstance(value, dict)
    assert value["total"] == 2
    ids = [item["session_id"] for item in value["sessions"]]
    assert ids == [SESSION, PEER]
    assert CROSS not in ids
    assert CHILD not in ids
    first = value["sessions"][0]
    assert first["current"] is True
    assert value["sessions"][1]["current"] is False
    # 元数据视图：不含消息正文
    assert "messages" not in first
    assert "SECRET BODY" not in outcome.content
    assert "messages" not in outcome.content


async def test_session_list_include_subagents_still_excludes_cross_workspace(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    outcome = await _call("session_list", _ctx(session_store=store), {"include_subagents": True})
    assert not outcome.is_error, outcome.content
    value = outcome.value
    assert isinstance(value, dict)
    ids = [item["session_id"] for item in value["sessions"]]
    assert ids == [SESSION, PEER, CHILD]
    assert CROSS not in ids
    child = next(item for item in value["sessions"] if item["session_id"] == CHILD)
    assert child["readonly"] is True
    assert child["parent_session"] == PEER


async def test_session_list_respects_limit_and_reports_total(tmp_path: Path) -> None:
    store = _store(tmp_path)
    outcome = await _call("session_list", _ctx(session_store=store), {"limit": 1})
    value = outcome.value
    assert isinstance(value, dict)
    assert len(value["sessions"]) == 1
    assert value["total"] == 2


async def test_session_list_without_current_cwd_fails_closed(tmp_path: Path) -> None:
    store = _store(tmp_path, cur_cwd="")
    outcome = await _call("session_list", _ctx(session_store=store))
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_BLOCKED)
    assert "工作区" in outcome.content


# —— 3. 同工作区边界与路径穿越 ——


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("session_read", {"session_id": CROSS}),
        ("session_search", {"query": "x", "session_id": CROSS}),
        ("session_history", {"session_id": CROSS}),
    ],
)
async def test_cross_workspace_targets_are_denied(
    tmp_path: Path, name: str, payload: dict[str, Any]
) -> None:
    store = _store(tmp_path)
    outcome = await _call(name, _ctx(session_store=store), payload)
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_DENIED)
    assert "其他工作区" in outcome.content
    assert store.load_calls == []


async def test_missing_session_is_not_found(tmp_path: Path) -> None:
    store = _store(tmp_path)
    outcome = await _call("session_read", _ctx(session_store=store), {"session_id": "s_missing"})
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_NOT_FOUND)
    assert store.load_calls == []


@pytest.mark.parametrize("bad", ["../../etc", "..\\..\\Windows\\win.ini", "../s_peer"])
async def test_path_traversal_like_session_id_never_reaches_load(tmp_path: Path, bad: str) -> None:
    store = _store(tmp_path)
    ctx = _ctx(session_store=store)
    read = await _call("session_read", ctx, {"session_id": bad})
    search = await _call("session_search", ctx, {"query": "x", "session_id": bad})
    history = await _call("session_history", ctx, {"session_id": bad})
    for outcome in (read, search, history):
        assert outcome.is_error
        assert outcome.code == str(ErrorCode.TOOL_NOT_FOUND)
    assert store.load_calls == []


async def test_no_workspace_info_fails_closed_for_read_tools(tmp_path: Path) -> None:
    store = _store(tmp_path, cur_cwd="")
    ctx = _ctx(session_store=store)
    read = await _call("session_read", ctx, {"session_id": PEER})
    search = await _call("session_search", ctx, {"query": "x"})
    history = await _call("session_history", ctx, {"session_id": PEER})
    for outcome in (read, search, history):
        assert outcome.is_error
        assert outcome.code == str(ErrorCode.TOOL_BLOCKED)
        assert "工作区" in outcome.content


# —— 4. session_read ——


async def test_session_read_returns_recent_messages_from_surface(
    tmp_path: Path,
) -> None:
    events = {
        PEER: await _events(
            tmp_path,
            PEER,
            [
                ("user", "第一条"),
                ("assistant", "回复一"),
                ("user", "第二条"),
                ("assistant", "回复二"),
                ("user", "第三条"),
            ],
        )
    }
    store = _store(tmp_path, events)
    outcome = await _call(
        "session_read", _ctx(session_store=store), {"session_id": PEER, "limit": 2}
    )

    assert not outcome.is_error, outcome.content
    value = outcome.value
    assert isinstance(value, dict)
    assert value["session_id"] == PEER
    assert value["total_messages"] == 5
    messages = value["messages"]
    assert [item["role"] for item in messages] == ["assistant", "user"]
    assert [item["text"] for item in messages] == ["回复二", "第三条"]
    assert all(isinstance(item["seq"], int) for item in messages)
    assert messages[-1]["seq"] > messages[0]["seq"]


async def test_session_read_truncates_single_message(tmp_path: Path) -> None:
    events = {PEER: await _events(tmp_path, PEER, [("user", "x" * 500)])}
    store = _store(tmp_path, events)
    outcome = await _call(
        "session_read",
        _ctx(session_store=store),
        {"session_id": PEER, "max_chars": 100},
    )
    assert not outcome.is_error, outcome.content
    value = outcome.value
    assert isinstance(value, dict)
    message = value["messages"][0]
    assert message["truncated"] is True
    assert len(message["text"]) <= 100
    assert message["text"].endswith("…")


async def test_session_read_allows_self_and_readonly_subagent(tmp_path: Path) -> None:
    events = {
        SESSION: await _events(tmp_path, SESSION, [("user", "我自己的历史")]),
        CHILD: await _events(tmp_path, CHILD, [("assistant", "子代理的结论")]),
    }
    store = _store(tmp_path, events)
    ctx = _ctx(session_store=store)
    own = await _call("session_read", ctx, {"session_id": SESSION})
    child = await _call("session_read", ctx, {"session_id": CHILD})
    assert not own.is_error, own.content
    assert not child.is_error, child.content


# —— 5. session_search ——


async def test_session_search_is_case_insensitive_with_snippet(tmp_path: Path) -> None:
    events = {
        PEER: await _events(
            tmp_path,
            PEER,
            [
                ("user", "please Deploy Pipeline now"),
                ("assistant", "Deploy Pipeline started"),
                ("user", "unrelated chatter"),
            ],
        )
    }
    store = _store(tmp_path, events)
    outcome = await _call(
        "session_search",
        _ctx(session_store=store),
        {"query": "deploy pipeline", "session_id": PEER, "limit": 10},
    )

    assert not outcome.is_error, outcome.content
    value = outcome.value
    assert isinstance(value, dict)
    matches = value["matches"]
    assert len(matches) == 2
    assert all(item["session_id"] == PEER for item in matches)
    assert [item["role"] for item in matches] == ["assistant", "user"]  # seq 倒序
    assert matches[0]["seq"] > matches[1]["seq"]
    assert "Deploy Pipeline started" in matches[0]["snippet"]
    assert value["scanned_sessions"] == 1
    assert value["truncated"] is False


async def test_session_search_scoped_to_one_session(tmp_path: Path) -> None:
    ws_a, _ = _ws(tmp_path)
    events = {
        PEER: await _events(tmp_path, PEER, [("user", "nothing about the word")]),
        "s_other": await _events(tmp_path, "s_other", [("user", "alpha appears here")]),
    }
    store = _store(
        tmp_path,
        events,
        extra_metas=[_meta("s_other", cwd=ws_a, created=T0 - timedelta(minutes=4))],
    )
    ctx = _ctx(session_store=store)

    scoped = await _call("session_search", ctx, {"query": "alpha", "session_id": PEER})
    assert not scoped.is_error, scoped.content
    scoped_value = scoped.value
    assert isinstance(scoped_value, dict)
    assert scoped_value["matches"] == []
    assert scoped_value["scanned_sessions"] == 1

    everywhere = await _call("session_search", ctx, {"query": "alpha"})
    assert not everywhere.is_error, everywhere.content
    all_value = everywhere.value
    assert isinstance(all_value, dict)
    assert [item["session_id"] for item in all_value["matches"]] == ["s_other"]
    assert all_value["matches"][0]["role"] == "user"


async def test_session_search_limit_marks_truncated(tmp_path: Path) -> None:
    events = {
        PEER: await _events(
            tmp_path,
            PEER,
            [
                ("user", "match one"),
                ("assistant", "match two"),
                ("user", "match three"),
            ],
        )
    }
    store = _store(tmp_path, events)
    outcome = await _call(
        "session_search",
        _ctx(session_store=store),
        {"query": "match", "session_id": PEER, "limit": 2},
    )
    value = outcome.value
    assert isinstance(value, dict)
    assert len(value["matches"]) == 2
    assert value["truncated"] is True
    assert value["matches"][0]["seq"] > value["matches"][1]["seq"]


# —— 6. session_history ——


async def _history_events(tmp_path: Path) -> list[SessionEvent]:
    return await _events(
        tmp_path,
        PEER,
        [
            ("turn_start", 1),
            ("step_start", 1, 1),
            ("tool_call",),
            ("tool_result", "file read ok"),
            ("step_end", 1, 1),
            ("assistant", "done"),
            ("turn_end", 1),
        ],
    )


async def test_session_history_filters_by_event_type(tmp_path: Path) -> None:
    store = _store(tmp_path, {PEER: await _history_events(tmp_path)})
    ctx = _ctx(session_store=store)

    calls = await _call("session_history", ctx, {"session_id": PEER, "event_types": ["tool_call"]})
    assert not calls.is_error, calls.content
    calls_value = calls.value
    assert isinstance(calls_value, dict)
    assert calls_value["total_events"] == 8
    assert [row["type"] for row in calls_value["events"]] == ["tool/call"]
    row = calls_value["events"][0]
    assert "read_file" in row["summary"]
    assert row["turn"] == 1
    assert row["step"] == 1

    mixed = await _call(
        "session_history",
        ctx,
        {"session_id": PEER, "event_types": ["turn/end", "tool/result"]},
    )
    mixed_value = mixed.value
    assert isinstance(mixed_value, dict)
    assert [row["type"] for row in mixed_value["events"]] == ["tool/result", "turn/end"]
    result_row, turn_row = mixed_value["events"]
    assert "✓" in result_row["summary"]
    assert "file read ok" in result_row["summary"]
    assert "completed" in turn_row["summary"]


async def test_session_history_limit_takes_tail(tmp_path: Path) -> None:
    store = _store(tmp_path, {PEER: await _history_events(tmp_path)})
    outcome = await _call(
        "session_history", _ctx(session_store=store), {"session_id": PEER, "limit": 2}
    )
    value = outcome.value
    assert isinstance(value, dict)
    assert value["total_events"] == 8
    assert [row["type"] for row in value["events"]] == ["assistant/message", "turn/end"]
    assert value["events"][0]["summary"].startswith("助手：done")


# —— 7. session_send ——


async def test_session_send_success_calls_backend(tmp_path: Path) -> None:
    sender = FakeSend()
    store = _store(tmp_path)
    outcome = await _call(
        "session_send",
        _ctx(session_store=store, session_send=sender),
        {"session_id": PEER, "message": "帮我看看测试为什么挂了"},
    )

    assert not outcome.is_error, outcome.content
    assert sender.calls == [(PEER, "帮我看看测试为什么挂了", SESSION)]
    value = outcome.value
    assert isinstance(value, dict)
    assert value["ok"] is True
    assert value["session_id"] == PEER
    assert value["reason"] == "completed"


async def test_session_send_busy_is_error(tmp_path: Path) -> None:
    sender = FakeSend({"ok": False, "error": "busy"})
    store = _store(tmp_path)
    outcome = await _call(
        "session_send",
        _ctx(session_store=store, session_send=sender),
        {"session_id": PEER, "message": "hi"},
    )
    assert outcome.is_error
    assert "正在运行" in outcome.content
    assert len(sender.calls) == 1


async def test_session_send_to_self_rejected(tmp_path: Path) -> None:
    sender = FakeSend()
    store = _store(tmp_path)
    outcome = await _call(
        "session_send",
        _ctx(session_store=store, session_send=sender),
        {"session_id": SESSION, "message": "hi"},
    )
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_DENIED)
    assert "自己" in outcome.content
    assert sender.calls == []


async def test_session_send_to_readonly_subagent_rejected(tmp_path: Path) -> None:
    sender = FakeSend()
    store = _store(tmp_path)
    outcome = await _call(
        "session_send",
        _ctx(session_store=store, session_send=sender),
        {"session_id": CHILD, "message": "hi"},
    )
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_DENIED)
    assert "只读" in outcome.content
    assert sender.calls == []


async def test_session_send_cross_workspace_denied(tmp_path: Path) -> None:
    sender = FakeSend()
    store = _store(tmp_path)
    outcome = await _call(
        "session_send",
        _ctx(session_store=store, session_send=sender),
        {"session_id": CROSS, "message": "hi"},
    )
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_DENIED)
    assert "其他工作区" in outcome.content
    assert sender.calls == []


async def test_session_send_without_backend_is_blocked(tmp_path: Path) -> None:
    store = _store(tmp_path)
    outcome = await _call(
        "session_send", _ctx(session_store=store), {"session_id": PEER, "message": "hi"}
    )
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_BLOCKED)


# —— 8. 子代理禁用与缺存储 ——


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("session_list", {}),
        ("session_read", {"session_id": PEER}),
        ("session_search", {"query": "x"}),
        ("session_history", {"session_id": PEER}),
        ("session_send", {"session_id": PEER, "message": "hi"}),
    ],
)
async def test_all_session_tools_blocked_for_subagent(
    tmp_path: Path, name: str, payload: dict[str, Any]
) -> None:
    sender = FakeSend()
    store = _store(tmp_path)
    ctx = _ctx(session_store=store, session_send=sender, is_subagent=True)
    outcome = await _call(name, ctx, payload)
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_BLOCKED)
    assert sender.calls == []
    assert store.load_calls == []


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("session_list", {}),
        ("session_read", {"session_id": PEER}),
        ("session_search", {"query": "x"}),
        ("session_history", {"session_id": PEER}),
        ("session_send", {"session_id": PEER, "message": "hi"}),
    ],
)
async def test_all_session_tools_blocked_without_store(name: str, payload: dict[str, Any]) -> None:
    outcome = await _call(name, _ctx(), payload)
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_BLOCKED)
