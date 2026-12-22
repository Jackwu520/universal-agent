"""LLM 追踪管理面 API 测试：鉴权、摘要/详情/对比/导出与脱敏。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.model.types import (
    LlmRequest,
    LlmTraceContext,
    user_text,
)
from universal_agent.security.permission import PermissionMode
from universal_agent.session.events import SessionEvent, SessionEventType
from universal_agent.session.store import SessionMeta

SELECTION = ModelSelection(provider="fake", model="m")


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        llm_trace_enabled=True,
        llm_trace_dir=data / "llm-trace",
    )


async def _runtime(settings: Settings) -> Runtime:
    registry = LlmRegistry()
    registry.register(FakeLlm([text_stream("hi")]), name="fake", make_default=SELECTION)
    return await Runtime.create(settings, llm=registry)


@pytest.fixture
def trace_app(tmp_path: Path):
    settings = _settings(tmp_path)
    runtime = asyncio.run(_runtime(settings))
    app = create_app(settings, runtime=runtime)
    return app, runtime


def _seed(runtime: Runtime) -> None:
    store = runtime.llm_trace_store
    payload = {
        "model": "m",
        "messages": [{"role": "system", "content": "规则"}, {"role": "user", "content": "问题"}],
        "tools": [
            {
                "type": "function",
                "function": {"name": "read_file", "description": "d", "parameters": {}},
            }
        ],
        "authorization": "Bearer sk-secret",
    }
    for request_id in ("before", "after"):
        ctx = LlmTraceContext(request_id=request_id, session_id="sess_1", agent_role="primary")
        req = LlmRequest(model="m", messages=[user_text("hi")], trace_context=ctx)
        handle = store.begin(req, payload)
        assert handle is not None
        handle.finish()


def test_trace_endpoints_require_admin(trace_app) -> None:
    app, runtime = trace_app
    _seed(runtime)

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        for path in (
            "/llm-trace/status",
            "/llm-trace/requests",
            "/llm-trace/requests/before",
            "/llm-trace/requests/before/raw",
            "/llm-trace/export",
        ):
            # 不带凭据 / 错误凭据都必须 403。
            assert client.get(path).status_code == 403, path
            assert client.get(path, headers={"x-ua-control-token": "wrong"}).status_code == 403, (
                path
            )


def test_trace_status_and_list_and_detail(trace_app) -> None:
    app, runtime = trace_app
    _seed(runtime)
    token = app.state.admin_token

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        headers = {"x-ua-control-token": token}

        status = client.get("/llm-trace/status", headers=headers).json()
        assert status["enabled"] is True
        assert status["records"] == 2
        assert len(status["categories"]) == 13
        # AGENTS.md 与长期记忆必须分栏统计（不能把项目规范混进记忆里）。
        assert any(cat["key"] == "agents_md" for cat in status["categories"])
        # D01：工具调用参数单列，与工具结果分开。
        assert any(cat["key"] == "tool_arguments" for cat in status["categories"])

        page = client.get("/llm-trace/requests", headers=headers).json()
        assert page["total"] == 2
        assert {row["request_id"] for row in page["items"]} == {"before", "after"}

        filtered = client.get(
            "/llm-trace/requests", params={"role": "subagent"}, headers=headers
        ).json()
        assert filtered["total"] == 0

        detail = client.get("/llm-trace/requests/before", headers=headers).json()
        assert detail["request"]["authorization"] == "[REDACTED]"
        assert "sk-secret" not in json.dumps(detail, ensure_ascii=False)

        raw = client.get("/llm-trace/requests/before/raw", headers=headers)
        assert raw.status_code == 200
        assert "sk-secret" not in raw.text


def test_trace_compare_and_export(trace_app) -> None:
    app, runtime = trace_app
    _seed(runtime)
    headers = {"x-ua-control-token": app.state.admin_token}

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        diff = client.get(
            "/llm-trace/compare", params={"before": "before", "after": "after"}, headers=headers
        ).json()
        assert diff["before"]["request_id"] == "before"
        assert diff["after"]["request_id"] == "after"
        assert "note" in diff

        exported = client.get("/llm-trace/export", params={"session_id": "sess_1"}, headers=headers)
        assert exported.status_code == 200
        assert "attachment" in exported.headers.get("content-disposition", "")
        assert "sk-secret" not in exported.text


# —— F02：context-events（追踪记录 × 会话日志的只读 join） ——


def _seed_context_record(runtime: Runtime, *, request_id: str, session_id: str) -> None:
    store = runtime.llm_trace_store
    payload = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "规则"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看图"},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": {
                                "kind": "image_data_ref",
                                "media": "data:image/png;base64",
                                "bytes": 43774,
                                "sha256_16": "abc123",
                            }
                        },
                    },
                ],
            },
        ],
    }
    ctx = LlmTraceContext(request_id=request_id, session_id=session_id, agent_role="primary")
    req = LlmRequest(model="m", messages=[user_text("hi")], trace_context=ctx)
    handle = store.begin(req, payload)
    assert handle is not None
    handle.finish()


def _append_session_events(runtime: Runtime, *, after_started: bool) -> None:
    """compaction / trimmed 在请求前，治理事件按参数放请求后；另有一条普通 tool/result。"""
    store = runtime.store
    now = datetime.now(UTC)
    asyncio.run(store.create(SessionMeta(session_id="sess_ctx", created=now)))
    base = now + (timedelta(seconds=5) if after_started else timedelta(0))
    events = [
        SessionEvent(
            seq=0,
            ts=base - timedelta(minutes=1),
            type=SessionEventType.COMPACTION,
            data={
                "start_seq": 1,
                "end_seq": 10,
                "before_chars": 5000,
                "after_chars": 300,
                "model": "m",
                "provider": "fake",
                "task_id": "lt-1",
            },
        ),
        SessionEvent(
            seq=1,
            ts=base - timedelta(seconds=30),
            type=SessionEventType.CONTEXT_TRIMMED,
            data={
                "start_seq": 11,
                "end_seq": 20,
                "before_chars": 800,
                "units": 3,
                "reason": "task_boundary",
            },
        ),
        SessionEvent(
            seq=2,
            ts=base + timedelta(seconds=5),
            type=SessionEventType.TOOL_RESULT,
            data={
                "message": {
                    "role": "tool",
                    "tool_call_id": "call_1",
                    "is_error": False,
                    "content": [
                        {
                            "type": "text",
                            "text": "[seq=3] 【结果治理】 策略=file 原文=21194字 显示=1509字 省略=19685字 全文=attachments/att-x",
                        }
                    ],
                },
            },
        ),
        SessionEvent(  # 无治理标记的普通工具结果：不得混进上下文事件
            seq=3,
            ts=base + timedelta(seconds=6),
            type=SessionEventType.TOOL_RESULT,
            data={
                "message": {
                    "role": "tool",
                    "tool_call_id": "call_2",
                    "is_error": False,
                    "content": "ok",
                }
            },
        ),
    ]
    for event in events:
        store.append("sess_ctx", event)
    asyncio.run(store.flush("sess_ctx"))


def test_context_events_joins_session_log(trace_app) -> None:
    app, runtime = trace_app
    _seed_context_record(runtime, request_id="ctxreq", session_id="sess_ctx")
    _append_session_events(runtime, after_started=True)
    headers = {"x-ua-control-token": app.state.admin_token}

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        resp = client.get("/llm-trace/requests/ctxreq/context-events", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["request_id"] == "ctxreq"
        assert data["session_id"] == "sess_ctx"
        # 图片字节开销单列（估算口径不含图，这里如实给出）。
        assert data["image_bytes_total"] == 43774
        assert data["image_count"] == 1
        kinds = [event["kind"] for event in data["events"]]
        assert kinds == ["compaction", "context_trimmed", "result_governance"]
        comp = data["events"][0]
        assert comp["before_request"] is True
        assert comp["summary"]["before_chars"] == 5000
        assert comp["summary"]["after_chars"] == 300
        assert comp["summary"]["degraded"] is False
        trim = data["events"][1]
        assert trim["summary"]["reason"] == "task_boundary"
        assert trim["summary"]["units"] == 3
        gov = data["events"][2]
        assert gov["before_request"] is False  # 治理事件时间戳在请求 started_at 之后
        assert gov["summary"]["original_chars"] == 21194
        assert gov["summary"]["omitted_chars"] == 19685
        assert gov["summary"]["tool_call_id"] == "call_1"
        # 普通工具结果不进入上下文事件。
        assert "tool/result" not in kinds and len(data["events"]) == 3


def test_context_events_missing_session_and_unknown_id(trace_app) -> None:
    app, runtime = trace_app
    _seed_context_record(runtime, request_id="ghostreq", session_id="sess_ghost")
    headers = {"x-ua-control-token": app.state.admin_token}

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        # 会话日志缺失：200 + 空事件，由前端显示「未知」，不猜测。
        resp = client.get("/llm-trace/requests/ghostreq/context-events", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["events"] == []
        assert data["image_bytes_total"] == 43774
        assert (
            client.get("/llm-trace/requests/nope/context-events", headers=headers).status_code
            == 404
        )
        # 与其它管理端点同权：无凭据 403。
        assert client.get("/llm-trace/requests/ghostreq/context-events").status_code == 403


def test_context_events_reports_corrupt_session_log(trace_app) -> None:
    """seq 断裂的损坏日志：如实上报读取失败，不伪装成「没有事件」。"""
    app, runtime = trace_app
    _seed_context_record(runtime, request_id="badlog", session_id="sess_bad")
    log_path = runtime.store.log_path("sess_bad")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        json.dumps(
            {
                "seq": 7,
                "ts": "2026-12-22T00:00:00+00:00",
                "type": "compaction",
                "data": {"start_seq": 1, "end_seq": 2, "before_chars": 10, "after_chars": 3},
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    headers = {"x-ua-control-token": app.state.admin_token}

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        resp = client.get("/llm-trace/requests/badlog/context-events", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["session_log_error"] is not None
        assert data["events"] == []
