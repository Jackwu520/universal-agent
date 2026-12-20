"""LLM 追踪管理面 API 测试：鉴权、摘要/详情/对比/导出与脱敏。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.intelligence.contracts.types import (
    LlmRequest,
    LlmTraceContext,
    user_text,
)
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.interfaces.api.app import create_app
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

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
        assert len(status["categories"]) == 12
        # AGENTS.md 与长期记忆必须分栏统计（不能把项目规范混进记忆里）。
        assert any(cat["key"] == "agents_md" for cat in status["categories"])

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
