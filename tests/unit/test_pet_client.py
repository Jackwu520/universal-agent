"""桌宠后端客户端：SSE 帧解析与各会话端点的请求/错误映射（用 MockTransport，不连真后端）。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from universal_agent.interfaces.api.common import sse_frame
from universal_agent.interfaces.desktop.pet.client import BackendClient, BackendError, parse_sse


def _sse(*frames: tuple[str, Any]) -> bytes:
    return "".join(sse_frame(name, data) for name, data in frames).encode("utf-8")


def _response(content: bytes) -> httpx.Response:
    return httpx.Response(200, content=content)


def _client(handler: Any) -> BackendClient:
    client = BackendClient("http://test.local", "tok")
    transport = httpx.MockTransport(handler)
    client._local.client = httpx.Client(
        base_url="http://test.local",
        headers={"x-ua-control-token": "tok"},
        transport=transport,
    )
    return client


# —— SSE 解析 ——


def test_parse_sse_unwraps_type_data_frames_and_ignores_comments() -> None:
    body = ": ping\n\n" + "".join(
        f"data: {json.dumps({'type': name, 'data': data}, ensure_ascii=False)}\n\n"
        for name, data in (
            ("agent/step-start", {"step": 1}),
            ("agent/turn-end", {"reason": "completed", "text": "好了"}),
        )
    )
    frames = list(parse_sse(_response(body.encode("utf-8"))))
    assert frames == [
        ("agent/step-start", {"step": 1}),
        ("agent/turn-end", {"reason": "completed", "text": "好了"}),
    ]


def test_parse_sse_supports_explicit_event_names_and_plain_data() -> None:
    body = 'event: custom\ndata: {"a": 1}\n\ndata: plain-text\n\n'
    frames = list(parse_sse(_response(body.encode("utf-8"))))
    assert frames[0] == ("custom", {"a": 1})
    assert frames[1] == ("", "plain-text")


# —— 会话与任务 ——


def test_create_session_cancel_and_stream_events() -> None:
    seen: list[tuple[str, str, dict[str, Any] | None, dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, dict(request.url.params), body))
        if request.url.path == "/sessions":
            return httpx.Response(200, json={"session_id": "s-1"})
        if request.url.path == "/sessions/s-1/cancel":
            return httpx.Response(200, json={"cancelled": True})
        if request.url.path == "/sessions/s-1/stream":
            return httpx.Response(
                200,
                content=_sse(
                    ("agent/tool-start", {"name": "app_control"}),
                    ("agent/turn-end", {"reason": "completed"}),
                ),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(404, json={"detail": "not found"})

    client = _client(handler)
    assert client.create_session(title="查天气") == "s-1"
    assert seen[-1][0:2] == ("POST", "/sessions")
    assert seen[-1][3] == {"title": "查天气", "personal": True}

    events: list[tuple[str, Any]] = []
    client.stream_events(
        "s-1", "帮我看下天气", on_event=lambda name, data: events.append((name, data))
    )
    assert seen[-1][0:2] == ("POST", "/sessions/s-1/stream")
    assert seen[-1][3] == {"text": "帮我看下天气"}
    assert [name for name, _ in events] == ["agent/tool-start", "agent/turn-end"]

    assert client.cancel("s-1") is True
    assert seen[-1][3] == {"scope": "turn", "reason": "桌宠 Esc 叫停"}


def test_approvals_questions_and_answers_roundtrip() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/sessions/s-1/approvals" and request.method == "GET":
            return httpx.Response(200, json=[{"tool_call_id": "c1", "tool": "run_command"}, "junk"])
        if path == "/sessions/s-1/approvals/c1":
            return httpx.Response(200, json={"resolved": True})
        if path == "/sessions/s-1/questions" and request.method == "GET":
            return httpx.Response(200, json=[{"question_id": "q1", "questions": []}])
        if path == "/sessions/s-1/questions/q1/answer":
            return httpx.Response(200, json={"resolved": True})
        return httpx.Response(404, json={"detail": "unknown"})

    client = _client(handler)
    assert client.pending_approvals("s-1") == [{"tool_call_id": "c1", "tool": "run_command"}]
    assert client.decide("s-1", "c1", approved=True) is True
    assert client.pending_questions("s-1") == [{"question_id": "q1", "questions": []}]
    assert client.answer("s-1", "q1", ["A"]) is True


# —— 轨迹流 ——


def test_iter_trajectory_yields_only_trajectory_frames_and_passes_since() -> None:
    params_seen: dict[str, str] = {}
    trajectory = {"seq": 7, "kind": "click", "payload": {"x": 1, "y": 2}}

    def handler(request: httpx.Request) -> httpx.Response:
        params_seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            content=_sse(
                ("pet/trajectory", trajectory),
                ("other/event", {"ignored": True}),
            ),
            headers={"content-type": "text/event-stream"},
        )

    client = _client(handler)
    rows = list(client.iter_trajectory(since=5, session_id="s-1"))
    assert rows == [trajectory]
    assert params_seen == {"since": "5", "session_id": "s-1"}


# —— 错误映射 ——


def test_backend_errors_map_connection_http_and_detail() -> None:
    calls = {"sessions": 0}

    def failing(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions":
            calls["sessions"] += 1
            if calls["sessions"] == 1:
                raise httpx.ConnectError("refused", request=request)
            return httpx.Response(200, json={"session_id": ""})
        if request.url.path == "/sessions/s-1/cancel":
            return httpx.Response(409, json={"detail": "conversation busy"})
        if request.url.path == "/sessions/s-1/approvals":
            return httpx.Response(404, json={"detail": ""})
        return httpx.Response(500, json={"detail": "unexpected"})

    client = _client(failing)
    with pytest.raises(BackendError) as exc_info:
        client.create_session()
    assert exc_info.value.status == 0 and "连不上后端" in exc_info.value.message

    with pytest.raises(BackendError) as exc_info:
        client.cancel("s-1")
    assert exc_info.value.status == 409 and exc_info.value.message == "conversation busy"

    with pytest.raises(BackendError) as exc_info:
        client.pending_approvals("s-1")
    assert exc_info.value.status == 404 and exc_info.value.message == "后端返回 404"

    with pytest.raises(BackendError) as exc_info:
        client.create_session()
    assert "session_id" in exc_info.value.message
