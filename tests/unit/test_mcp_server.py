"""MCP 服务端单元测试：JSON-RPC 方法、工具清单、executor 执行链与 fail-closed 审批。

不启动子进程：用 `handle_raw` 逐行驱动协议，用假 read/write 驱动 `serve` 循环；
工具是本地注册的最小 READ / WRITE 定义，验证 `tools/call` 确实经 `ToolExecutor.run`。
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from universal_agent.kernel.clock import FrozenClock
from universal_agent.mcp.server import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PROTOCOL_VERSION,
    SERVER_NAME,
    McpServer,
)
from universal_agent.security.permission import DangerLevel, PermissionMode, Policy
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import ToolRegistry
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolImage,
    ToolOutcome,
)


class EchoArgs(BaseModel):
    text: str = Field(min_length=1, max_length=50)


class WriteArgs(BaseModel):
    name: str = Field(min_length=1, max_length=50)


def _registry(calls: list[str], *, image_path: str = "") -> ToolRegistry:
    async def echo(ctx: ToolContext, args: EchoArgs) -> ToolOutcome:
        del ctx
        calls.append(f"echo:{args.text}")
        return ToolOutcome(content=f"echo:{args.text}")

    async def write_demo(ctx: ToolContext, args: WriteArgs) -> ToolOutcome:
        del ctx
        calls.append(f"write:{args.name}")
        return ToolOutcome(content=f"wrote:{args.name}")

    async def shot(ctx: ToolContext, args: EchoArgs) -> ToolOutcome:
        del ctx, args
        calls.append("shot")
        images = (
            [ToolImage(path=image_path, media_type="image/png", caption="截图说明")]
            if image_path
            else []
        )
        return ToolOutcome(content="shot done", images=images)

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="echo",
            description="回显输入文本",
            args_model=EchoArgs,
            handler=echo,
            danger=DangerLevel.READ,
        )
    )
    registry.register(
        ToolDefinition(
            name="write_demo",
            description="写一段演示内容",
            args_model=WriteArgs,
            handler=write_demo,
            danger=DangerLevel.WRITE,
        )
    )
    registry.register(
        ToolDefinition(
            name="shot",
            description="返回一张附图",
            args_model=EchoArgs,
            handler=shot,
            danger=DangerLevel.READ,
        )
    )
    return registry


def _server(
    mode: PermissionMode = PermissionMode.ASK,
    *,
    image_path: str = "",
) -> tuple[McpServer, list[str]]:
    calls: list[str] = []
    registry = _registry(calls, image_path=image_path)
    executor = ToolExecutor(registry, Policy(mode=mode), clock=FrozenClock())
    context = ToolContext(session_id="mcp-unit", turn=0, step=0)
    return McpServer(executor, context=context), calls


async def _rpc(server: McpServer, payload: dict[str, Any] | str) -> dict[str, Any]:
    raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    out = await server.handle_raw(raw)
    assert out is not None, "expected a response line"
    data = json.loads(out)
    assert isinstance(data, dict)
    return data


async def test_initialize_ping_and_notifications() -> None:
    server, calls = _server()
    init = await _rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "client", "version": "0.1"},
            },
        },
    )
    assert init["id"] == 1
    assert init["result"]["protocolVersion"] == PROTOCOL_VERSION
    assert init["result"]["capabilities"] == {"tools": {}}
    assert init["result"]["serverInfo"]["name"] == SERVER_NAME
    assert init["result"]["serverInfo"]["version"]
    assert server.protocol_version == PROTOCOL_VERSION

    # initialized 通知不回响应，只翻转状态；ping 回空结果对象。
    assert server.initialized is False
    assert (
        await server.handle_raw(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        )
        is None
    )
    assert server.initialized is True
    ping = await _rpc(server, {"jsonrpc": "2.0", "id": "p1", "method": "ping"})
    assert ping == {"jsonrpc": "2.0", "id": "p1", "result": {}}
    assert calls == []


async def test_tools_list_exposes_registry_schemas() -> None:
    server, _ = _server()
    data = await _rpc(server, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = data["result"]["tools"]
    assert [tool["name"] for tool in tools] == ["echo", "shot", "write_demo"]
    echo = next(tool for tool in tools if tool["name"] == "echo")
    assert echo["description"] == "回显输入文本"
    schema = echo["inputSchema"]
    assert schema["type"] == "object"
    assert "text" in schema["properties"]
    assert "text" in schema.get("required", [])
    assert schema["properties"]["text"]["maxLength"] == 50


async def test_serve_loop_handles_lines_and_eof() -> None:
    server, calls = _server(PermissionMode.ALLOW)
    lines = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
        "\n",
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "echo", "arguments": {"text": "hi"}},
            }
        ),
    ]
    iterator = iter(lines)

    async def read_line() -> str | None:
        return next(iterator, None)

    writes: list[str] = []

    async def write_line(payload: str) -> None:
        writes.append(payload)

    await server.serve(read_line=read_line, write_line=write_line)
    assert len(writes) == 2
    assert json.loads(writes[0])["id"] == 1
    second = json.loads(writes[1])
    assert second["id"] == 2
    assert second["result"]["isError"] is False
    assert second["result"]["content"][0] == {"type": "text", "text": "echo:hi"}
    assert calls == ["echo:hi"]


async def test_tools_call_read_tool_succeeds_in_ask_mode() -> None:
    server, calls = _server(PermissionMode.ASK)
    data = await _rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "echo", "arguments": {"text": "你好"}},
        },
    )
    result = data["result"]
    assert result["isError"] is False
    assert result["content"] == [{"type": "text", "text": "echo:你好"}]
    assert calls == ["echo:你好"]


async def test_tools_call_write_tool_fails_closed_without_approver() -> None:
    server, calls = _server(PermissionMode.ASK)
    data = await _rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "write_demo", "arguments": {"name": "x"}},
        },
    )
    result = data["result"]
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "TOOL_DENIED" in text
    assert "requires approval but no approver is configured" in text
    # 审批被拒时 handler 不得执行（无副作用）。
    assert calls == []


async def test_tools_call_write_tool_allowed_in_allow_mode() -> None:
    server, calls = _server(PermissionMode.ALLOW)
    data = await _rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "write_demo", "arguments": {"name": "report"}},
        },
    )
    result = data["result"]
    assert result["isError"] is False
    assert result["content"] == [{"type": "text", "text": "wrote:report"}]
    assert calls == ["write:report"]


async def test_tools_call_unknown_tool_and_invalid_arguments_are_tool_errors() -> None:
    server, calls = _server(PermissionMode.ALLOW)
    unknown = await _rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "no_such_tool", "arguments": {}},
        },
    )
    assert unknown["result"]["isError"] is True
    assert "TOOL_NOT_FOUND" in unknown["result"]["content"][0]["text"]

    invalid = await _rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "echo", "arguments": {"text": ""}},
        },
    )
    assert invalid["result"]["isError"] is True
    assert "TOOL_INVALID_ARGUMENTS" in invalid["result"]["content"][0]["text"]
    assert calls == []


async def test_protocol_level_errors() -> None:
    server, _ = _server()

    bad_json = await _rpc(server, "{not-json")
    assert bad_json["id"] is None
    assert bad_json["error"]["code"] == PARSE_ERROR

    not_object = await _rpc(server, "[1, 2]")
    assert not_object["error"]["code"] == INVALID_REQUEST
    assert not_object["id"] is None

    bad_version = await _rpc(server, {"jsonrpc": "1.0", "id": 8, "method": "ping"})
    assert bad_version["error"]["code"] == INVALID_REQUEST
    assert bad_version["id"] == 8

    bad_id = await _rpc(server, {"jsonrpc": "2.0", "id": [1], "method": "ping"})
    assert bad_id["error"]["code"] == INVALID_REQUEST
    assert bad_id["id"] is None

    unknown_method = await _rpc(server, {"jsonrpc": "2.0", "id": 9, "method": "resources/list"})
    assert unknown_method["error"]["code"] == METHOD_NOT_FOUND
    assert "resources/list" in unknown_method["error"]["message"]

    missing_name = await _rpc(
        server,
        {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": ""}},
    )
    assert missing_name["error"]["code"] == INVALID_PARAMS

    bad_arguments = await _rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "echo", "arguments": ["x"]},
        },
    )
    assert bad_arguments["error"]["code"] == INVALID_PARAMS

    bad_params = await _rpc(
        server, {"jsonrpc": "2.0", "id": 12, "method": "tools/list", "params": [1]}
    )
    assert bad_params["error"]["code"] == INVALID_PARAMS

    # 通知里的非法 params 也不回响应。
    assert (
        await server.handle_raw(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": [1]})
        )
        is None
    )


async def test_internal_error_is_reported_without_crashing() -> None:
    registry = ToolRegistry()

    async def boom(ctx: ToolContext, args: EchoArgs) -> ToolOutcome:
        del ctx, args
        raise RuntimeError("handler exploded")

    registry.register(
        ToolDefinition(
            name="boom",
            description="总是抛异常",
            args_model=EchoArgs,
            handler=boom,
            danger=DangerLevel.READ,
        )
    )
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=FrozenClock())
    server = McpServer(executor, context=ToolContext(session_id="mcp-err", turn=0, step=0))

    # executor 自己会把异常收成 TOOL_FAILED 结果；协议层不会因此崩溃。
    data = await _rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {"name": "boom", "arguments": {"text": "x"}},
        },
    )
    assert "result" in data
    assert data["result"]["isError"] is True
    assert "TOOL_FAILED" in data["result"]["content"][0]["text"]
    assert INTERNAL_ERROR == -32603


async def test_image_blocks_are_encoded_and_missing_images_degrade(tmp_path: Path) -> None:
    png = tmp_path / "shot.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\nfake-image-body")

    server, _ = _server(PermissionMode.ASK, image_path=str(png))
    data = await _rpc(
        server,
        {
            "jsonrpc": "2.0",
            "id": 14,
            "method": "tools/call",
            "params": {"name": "shot", "arguments": {"text": "x"}},
        },
    )
    blocks = data["result"]["content"]
    assert blocks[0] == {"type": "text", "text": "shot done"}
    assert blocks[1] == {"type": "text", "text": "截图说明"}
    image = blocks[2]
    assert image["type"] == "image"
    assert image["mimeType"] == "image/png"
    assert base64.b64decode(image["data"]) == b"\x89PNG\r\n\x1a\nfake-image-body"

    missing_server, _ = _server(PermissionMode.ASK, image_path=str(tmp_path / "missing.png"))
    missing = await _rpc(
        missing_server,
        {
            "jsonrpc": "2.0",
            "id": 15,
            "method": "tools/call",
            "params": {"name": "shot", "arguments": {"text": "x"}},
        },
    )
    missing_blocks = missing["result"]["content"]
    assert missing["result"]["isError"] is False
    assert all(block["type"] == "text" for block in missing_blocks)
    assert any("不可读" in block["text"] for block in missing_blocks)
