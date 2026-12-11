"""产品层端到端：装配 → 对话 → 审批 → 落盘 → 恢复，以及 HTTP API。"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.extensions.capabilities.contracts.types import ToolContext
from universal_agent.extensions.integrations.external_apis.connector import (
    ConnectorSpec,
    HttpConnector,
    HttpToolSpec,
)
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    PermissionMode,
)

SELECTION = ModelSelection(provider="fake", model="m")


class ScriptedApprover:
    def __init__(self, approved: bool) -> None:
        self.approved = approved
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return ApprovalOutcome(approved=self.approved, note="scripted")


def settings_for(tmp_path: Path, *, permission: PermissionMode = PermissionMode.ASK) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=permission,
    )


async def runtime_for(tmp_path: Path, script: list[object], *, permission: PermissionMode = PermissionMode.ASK) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(
        settings_for(tmp_path, permission=permission), llm=registry
    )
    return runtime, fake


async def test_end_to_end_turn_with_approval(tmp_path: Path) -> None:
    script = [
        tool_stream([("c1", "write_file", {"path": "notes.txt", "content": "hello"})]),
        text_stream("写好了"),
    ]
    runtime, fake = await runtime_for(tmp_path, script)
    try:
        log = await runtime.new_session(title="e2e")
        approver = ScriptedApprover(True)
        agent = runtime.agent(log, approver=approver)
        agent.send("写一个文件")

        result = await agent.run_turn()

        assert result is not None
        assert result.reason is TurnEndReason.COMPLETED
        assert (tmp_path / "notes.txt").read_text(encoding="utf-8") == "hello"
        assert approver.requests[0].tool == "write_file"

        kinds = [event.type for event in log.events]
        assert SessionEventType.APPROVAL_ASKED in kinds
        assert SessionEventType.APPROVAL_DECIDED in kinds
        assert kinds.index(SessionEventType.APPROVAL_ASKED) < kinds.index(
            SessionEventType.APPROVAL_DECIDED
        )

        # 恢复：新 Runtime 打开同一个 session，历史与统计都在。
        # surface 的第一条是 system（规则已经入院），其后才是对话本身。
        reopened = await runtime.open_session(str(log.session_id))
        assert [m.role for m in reopened.surface()] == [
            "system",
            "user",
            "assistant",
            "tool",
            "assistant",
        ]
        assert fake.calls == 2
    finally:
        await runtime.close()


async def test_denied_approval_blocks_write(tmp_path: Path) -> None:
    script = [
        tool_stream([("c1", "write_file", {"path": "no.txt", "content": "x"})]),
        text_stream("被拒绝了"),
    ]
    runtime, _ = await runtime_for(tmp_path, script)
    try:
        log = await runtime.new_session()
        agent = runtime.agent(log, approver=ScriptedApprover(False))
        agent.send("写文件")
        await agent.run_turn()
        assert not (tmp_path / "no.txt").exists()
        result = next(e for e in log.events if e.type is SessionEventType.TOOL_RESULT)
        assert result.tool_result_code() == ErrorCode.TOOL_DENIED
    finally:
        await runtime.close()


async def test_memory_tool_then_recall(tmp_path: Path) -> None:
    script = [
        tool_stream([("c1", "memory_write", {"text": "部署用 uvicorn 起在 8000 端口", "tags": "deploy"})]),
        text_stream("记住了"),
        text_stream("查到了"),
    ]
    runtime, _ = await runtime_for(tmp_path, script, permission=PermissionMode.ALLOW)
    try:
        log = await runtime.new_session()
        agent = runtime.agent(log)
        agent.send("记住部署方式")
        await agent.run_turn()
        assert runtime.memory.search("部署端口")
        assert (tmp_path / ".ua" / "memory.jsonl").exists()
    finally:
        await runtime.close()


async def test_connector_tool_against_mock_transport(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/users/42"
        return httpx.Response(200, json={"id": 42, "name": "ada"})

    spec = ConnectorSpec(
        id="gh",
        base_url="https://api.example.test",
        tools=[
            HttpToolSpec(
                name="get_user",
                description="取用户",
                path="/users/{user_id}",
                parameters={
                    "type": "object",
                    "properties": {"user_id": {"type": "string"}},
                    "required": ["user_id"],
                },
            )
        ],
    )
    connector = HttpConnector(spec, client=httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.example.test"))
    try:
        tool = connector.tools()[0]
        assert tool.name == "gh_get_user"
        outcome = await tool.handler(ToolContext(session_id="s", turn=1, step=1), tool.args_model(user_id="42"))
        assert outcome.is_error is False
        assert '"name": "ada"' in outcome.content
    finally:
        await connector.aclose()


def test_api_smoke(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from universal_agent.interfaces.api.app import create_app

    async def build() -> Runtime:
        runtime, _ = await runtime_for(tmp_path, [text_stream("hi")], permission=PermissionMode.ALLOW)
        return runtime

    import asyncio

    runtime = asyncio.run(build())
    app = create_app(settings_for(tmp_path), runtime=runtime)
    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        names = {tool["name"] for tool in client.get("/tools").json()}
        assert "read_file" in names

        created = client.post("/sessions", json={"title": "api"}).json()
        session_id = created["session_id"]
        listing = client.get("/sessions").json()
        assert listing[0]["session_id"] == session_id

        detail = client.get(f"/sessions/{session_id}").json()
        assert detail["meta"]["title"] == "api"
        assert client.get("/sessions/s_missing").status_code == 404


_ = pytest
