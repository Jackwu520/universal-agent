"""智能体发现接口（Agent Hub M0）冒烟：鉴权、列表、自定义登记/启停/删除。"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from universal_agent.agenthub.catalog import BUILTIN_AGENTS
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelCapability, ModelSelection
from universal_agent.security.permission import PermissionMode


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
        tool_discovery_threshold=100_000,
    )


async def test_agenthub_routes_require_admin_and_manage_custom_agent(tmp_path: Path) -> None:
    registry = LlmRegistry()
    from fakes.fake_llm import FakeLlm

    fake = FakeLlm([])
    registry.register(
        fake,
        name="fake",
        make_default=ModelSelection(
            provider="fake",
            model="agenthub-test",
            capability=ModelCapability(image_input=True),
        ),
    )
    runtime = await Runtime.create(_settings(tmp_path), llm=registry)
    app = create_app(_settings(tmp_path), runtime=runtime)
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            assert client.get("/agenthub/agents").status_code == 403

            listed = client.get("/agenthub/agents", headers=headers)
            assert listed.status_code == 200, listed.text
            body = listed.json()
            assert len(body["items"]) == len(BUILTIN_AGENTS)
            assert body["counts"]["total"] == len(BUILTIN_AGENTS)
            assert body["scanned_at"]

            created = client.post(
                "/agenthub/agents/custom",
                headers=headers,
                json={"name": "Demo Agent", "command": "ua-missing-cli-xyz --headless"},
            )
            assert created.status_code == 201, created.text
            custom = next(item for item in created.json()["items"] if item["kind"] == "custom")
            assert custom["available"] is False
            assert custom["enabled"] is False

            # 未安装的自定义智能体不能启用。
            denied = client.patch(
                f"/agenthub/agents/{custom['id']}",
                headers=headers,
                json={"enabled": True},
            )
            assert denied.status_code == 409
            assert denied.json()["detail"]["code"] == "AGENT_UNAVAILABLE"

            builtin_delete = client.delete("/agenthub/agents/claude-code", headers=headers)
            assert builtin_delete.status_code == 400
            assert builtin_delete.json()["detail"]["code"] == "AGENT_NOT_CUSTOM"

            missing = client.patch(
                "/agenthub/agents/no-such-agent",
                headers=headers,
                json={"enabled": False},
            )
            assert missing.status_code == 404
            assert missing.json()["detail"]["code"] == "AGENT_NOT_FOUND"

            removed = client.delete(f"/agenthub/agents/{custom['id']}", headers=headers)
            assert removed.status_code == 200, removed.text
            assert not any(item["kind"] == "custom" for item in removed.json()["items"])
    finally:
        await runtime.close()


async def test_agenthub_command_override_route(tmp_path: Path) -> None:
    registry = LlmRegistry()
    from fakes.fake_llm import FakeLlm

    fake = FakeLlm([])
    registry.register(
        fake,
        name="fake",
        make_default=ModelSelection(
            provider="fake",
            model="agenthub-command",
            capability=ModelCapability(image_input=True),
        ),
    )
    runtime = await Runtime.create(_settings(tmp_path), llm=registry)
    app = create_app(_settings(tmp_path), runtime=runtime)
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            denied = client.put("/agenthub/agents/codex/command", json={"command": "x"})
            assert denied.status_code == 403

            overridden = client.put(
                "/agenthub/agents/codex/command",
                headers=headers,
                json={"command": "ua-missing-cli-xyz --flag"},
            )
            assert overridden.status_code == 200, overridden.text
            codex = next(item for item in overridden.json()["items"] if item["id"] == "codex")
            assert codex["available"] is False
            assert codex["executable"] is None
            assert codex["command"] == "ua-missing-cli-xyz --flag"
            saved = json.loads((tmp_path / ".ua" / "agents.json").read_text(encoding="utf-8"))
            assert saved["agent_cmd_overrides"] == {"codex": "ua-missing-cli-xyz --flag"}

            cleared = client.put(
                "/agenthub/agents/codex/command", headers=headers, json={"command": None}
            )
            assert cleared.status_code == 200, cleared.text
            codex_cleared = next(item for item in cleared.json()["items"] if item["id"] == "codex")
            assert codex_cleared["command"] is None
            saved_cleared = json.loads(
                (tmp_path / ".ua" / "agents.json").read_text(encoding="utf-8")
            )
            assert saved_cleared["agent_cmd_overrides"] == {}

            missing = client.put(
                "/agenthub/agents/no-such-agent/command", headers=headers, json={"command": "x"}
            )
            assert missing.status_code == 404
            assert missing.json()["detail"]["code"] == "AGENT_NOT_FOUND"

            bad = client.put(
                "/agenthub/agents/claude-code/command",
                headers=headers,
                json={"command": "line1\nline2"},
            )
            assert bad.status_code == 400
            assert bad.json()["detail"]["code"] == "AGENT_INVALID"
    finally:
        await runtime.close()
