"""P2-6 接线：bootstrap 装配入口把 Runtime 工具集接成 MCP 服务端。

覆盖：initialize / tools/list 暴露真实注册表、`tools/call` 经 `_turn_deps` 产出的
执行器与服务袋（读工具成功、写工具按权限档位放行）、无审批宿主时 ASK fail-closed。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.bootstrap.mcp_serve import build_mcp_server
from universal_agent.config.settings import Settings
from universal_agent.mcp.server import PROTOCOL_VERSION, McpServer
from universal_agent.model.registry import LlmRegistry, ModelCapability, ModelSelection
from universal_agent.security.permission import PermissionMode


def _settings(tmp_path: Path, *, permission: PermissionMode) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=permission,
        task_driver=False,
        tool_discovery_threshold=100_000,
    )


async def _runtime(tmp_path: Path, *, permission: PermissionMode) -> Runtime:
    fake = FakeLlm([])
    registry = LlmRegistry()
    registry.register(
        fake,
        name="fake",
        make_default=ModelSelection(
            provider="fake",
            model="mcp-test-model",
            capability=ModelCapability(image_input=True),
        ),
    )
    return await Runtime.create(_settings(tmp_path, permission=permission), llm=registry)


async def _call(server: McpServer, payload: dict[str, Any]) -> dict[str, Any]:
    raw = await server.handle_raw(json.dumps(payload, ensure_ascii=False))
    assert raw is not None
    data = json.loads(raw)
    assert isinstance(data, dict)
    return data


async def test_build_mcp_server_exposes_runtime_tools(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path, permission=PermissionMode.ASK)
    try:
        server = await build_mcp_server(runtime)
        init = await _call(
            server,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": PROTOCOL_VERSION},
            },
        )
        assert init["result"]["protocolVersion"] == PROTOCOL_VERSION
        assert init["result"]["capabilities"] == {"tools": {}}

        listed = await _call(server, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = listed["result"]["tools"]
        names = {tool["name"] for tool in tools}
        # 真实 Runtime 注册表里的内置工具都在清单里（不是伪造的假列表）。
        assert {"env_list", "env_create", "read_file", "shell"} <= names
        env_create = next(tool for tool in tools if tool["name"] == "env_create")
        schema = env_create["inputSchema"]
        assert schema["type"] == "object"
        assert set(schema["properties"]) == {"name", "description"}
    finally:
        await runtime.close()


async def test_tools_call_read_tool_uses_injected_services(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path, permission=PermissionMode.ASK)
    try:
        assert runtime.env_store is not None
        runtime.env_store.create("HOST_VAR", "宿主登记")
        server = await build_mcp_server(runtime)
        data = await _call(
            server,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "env_list", "arguments": {}},
            },
        )
        result = data["result"]
        assert result["isError"] is False
        text = result["content"][0]["text"]
        assert "HOST_VAR（未填值）：宿主登记" in text
    finally:
        await runtime.close()


async def test_tools_call_write_tool_fails_closed_in_ask_mode(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path, permission=PermissionMode.ASK)
    try:
        server = await build_mcp_server(runtime)
        data = await _call(
            server,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "env_create",
                    "arguments": {"name": "DEMO_KEY", "description": "演示用密钥"},
                },
            },
        )
        result = data["result"]
        assert result["isError"] is True
        text = result["content"][0]["text"]
        assert "TOOL_DENIED" in text
        assert "requires approval but no approver is configured" in text
        # 被拒的写调用没有落到存储里。
        assert runtime.env_store is not None
        assert runtime.env_store.list_public() == []
    finally:
        await runtime.close()


async def test_tools_call_write_tool_runs_in_allow_mode(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path, permission=PermissionMode.ALLOW)
    try:
        server = await build_mcp_server(runtime)
        data = await _call(
            server,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "env_create",
                    "arguments": {"name": "DEMO_KEY", "description": "演示用密钥"},
                },
            },
        )
        result = data["result"]
        assert result["isError"] is False
        assert "已创建环境变量 DEMO_KEY" in result["content"][0]["text"]
        assert runtime.env_store is not None
        assert [item["name"] for item in runtime.env_store.list_public()] == ["DEMO_KEY"]
    finally:
        await runtime.close()


def test_cli_registers_mcp_serve_command() -> None:
    from universal_agent.interfaces.cli.cli import app as cli_app

    command_names = {command.name for command in cli_app.registered_commands}
    assert "mcp-serve" in command_names
