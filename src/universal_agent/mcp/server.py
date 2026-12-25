"""MCP 服务端（stdio JSON-RPC 行协议）。

把本机工具注册表按 MCP 协议暴露给外部客户端：`initialize` / `ping` / `tools/list` /
`tools/call`。四个实现要点：

1. **复用完整执行链**：`tools/call` 不直接调 handler，而是构造 `ToolCallBlock` 交给
   `ToolExecutor.run`——参数校验、权限策略、审批、有效性/重放/不可逆守卫都会生效，
   不另起一条旁路。
2. **无交互审批时 fail-closed**：MCP 连接没有审批宿主（`approver=None`），
   `ToolExecutor` 对任何 ASK 决策直接返回 `TOOL_DENIED`（"requires approval but no
   approver is configured"）。写/执行类工具默认不会静默执行；需要放开时由启动方显式
   把权限档位设成 `allow`。
3. **stdout 只写协议**：响应是一行一条的 JSON-RPC；日志与异常全部走 logging（stderr），
   绝不往 stdout 打印杂讯，否则客户端解析会崩。
4. **工具级错误走 `isError`**：未知工具、参数非法、被策略拒绝等，仍作为 `tools/call`
   的正常结果返回（`isError: true`，文本带 `TOOL_*` 错误码）；只有 JSON-RPC 层面的
   请求错误（解析失败、方法不存在、params 非法、内部异常）才用 `error` 对象。

分层：本模块在 `mcp` 域（RANK 14），只依赖 `tool` / `model`，不 import `bootstrap` /
`interfaces`；Runtime 侧的装配入口在 `bootstrap/mcp_serve.py`。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import sys
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from universal_agent.mcp.protocol import (
    JSONRPC_VERSION,
    PROTOCOL_VERSION,
    strip_drive_leading_slash,
)
from universal_agent.model.types import ToolCallBlock
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import ToolRegistry
from universal_agent.tool.types import ToolContext, ToolImage, ToolOutcome

_LOGGER = logging.getLogger(__name__)

SERVER_NAME = "universal-agent"
SERVER_VERSION = "0.1.0"

# JSON-RPC 2.0 标准错误码。
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

# 单张图片编码进文本行前的上限：MCP 响应是一行 JSON，过大的图会把客户端读循环撑爆。
MAX_IMAGE_BYTES = 24 * 1024 * 1024


class _RpcError(Exception):
    """协议层请求错误：会变成 JSON-RPC 的 `error` 对象。"""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _error_response(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _result_response(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def _file_uri_to_path(value: str) -> Path:
    """把 `ToolImage.path`（绝对路径或 file:// URL）转成本地路径。"""
    if value.startswith("file://"):
        raw = value[len("file://") :]
        # file:///C:/x → /C:/x：Windows 盘符路径去掉多余的前导斜杠。
        return Path(strip_drive_leading_slash(unquote(raw)))
    return Path(value)


def _read_image_bytes(path: str) -> bytes | None:
    """读取一张工具附图；不可读或超过上限返回 None（调用方降级成文本说明）。"""
    try:
        target = _file_uri_to_path(path)
        if not target.is_file() or target.stat().st_size > MAX_IMAGE_BYTES:
            return None
        return target.read_bytes()
    except OSError:
        return None


def _input_schema(parameters: dict[str, Any]) -> dict[str, Any]:
    """把工具的 JSON Schema 规范成 MCP `inputSchema`（根必须是对象 Schema）。"""
    schema = dict(parameters)
    schema.setdefault("type", "object")
    if schema.get("type") == "object":
        schema.setdefault("properties", {})
    return schema


def _write_stdout_line(payload: str) -> None:
    sys.stdout.write(payload + "\n")
    sys.stdout.flush()


ReadLine = Callable[[], Awaitable[str | None]]
WriteLine = Callable[[str], Awaitable[None]]


class McpServer:
    """stdio MCP 服务端：把一个 `ToolExecutor` 的工具集暴露成 JSON-RPC 方法。"""

    def __init__(
        self,
        executor: ToolExecutor,
        *,
        context: ToolContext,
        registry: ToolRegistry | None = None,
        server_name: str = SERVER_NAME,
        server_version: str = SERVER_VERSION,
        protocol_version: str = PROTOCOL_VERSION,
    ) -> None:
        self._executor = executor
        self._registry = registry if registry is not None else executor.registry
        self._context = context
        self._server_name = server_name
        self._server_version = server_version
        self._protocol_version = protocol_version
        self._turn = 0
        self._call_seq = 0
        self._initialized = False

    @property
    def initialized(self) -> bool:
        return self._initialized

    @property
    def protocol_version(self) -> str:
        return self._protocol_version

    # —— 行级入口 ——

    async def handle_raw(self, line: str) -> str | None:
        """处理一行输入，返回一行响应；通知/空行返回 None。**不会抛异常**。"""
        text = line.strip()
        if not text:
            return None
        try:
            message = json.loads(text)
        except json.JSONDecodeError as exc:
            payload = _error_response(None, PARSE_ERROR, f"Parse error: {exc.msg}")
            return json.dumps(payload, ensure_ascii=False)
        if not isinstance(message, dict):
            payload = _error_response(
                None, INVALID_REQUEST, "Invalid Request: message must be a JSON object"
            )
            return json.dumps(payload, ensure_ascii=False)
        response = await self._handle_object(message)
        if response is None:
            return None
        return json.dumps(response, ensure_ascii=False)

    async def serve(self, *, read_line: ReadLine, write_line: WriteLine) -> None:
        """按行读写循环：读到 EOF 或读写失败就结束。"""
        while True:
            try:
                line = await read_line()
            except Exception as exc:  # pragma: no cover - IO 层异常
                _LOGGER.warning("MCP server input failed: %s", exc)
                return
            if line is None:
                return
            payload = await self.handle_raw(line)
            if payload is None:
                continue
            try:
                await write_line(payload)
            except Exception as exc:  # pragma: no cover - 客户端断开
                _LOGGER.warning("MCP server output failed: %s", exc)
                return

    async def serve_stdio(self) -> None:
        """从标准输入逐行读 JSON-RPC、往标准输出逐行写响应；EOF 退出。"""

        async def _read() -> str | None:
            text = await asyncio.to_thread(sys.stdin.readline)
            return None if text == "" else text

        async def _write(payload: str) -> None:
            await asyncio.to_thread(_write_stdout_line, payload)

        await self.serve(read_line=_read, write_line=_write)

    # —— 协议分发 ——

    async def _handle_object(self, message: dict[str, Any]) -> dict[str, Any] | None:
        has_id = "id" in message
        request_id = message.get("id")
        valid_id = request_id is None or isinstance(request_id, (str, int))
        method = message.get("method")
        if message.get("jsonrpc") != JSONRPC_VERSION or not isinstance(method, str) or not method:
            error_id = request_id if has_id and valid_id else None
            return _error_response(
                error_id,
                INVALID_REQUEST,
                'Invalid Request: expected jsonrpc="2.0" and a method string',
            )
        if has_id and not valid_id:
            return _error_response(
                None, INVALID_REQUEST, "Invalid Request: id must be a string, number or null"
            )
        params = message.get("params")
        if params is not None and not isinstance(params, dict):
            if not has_id:
                return None
            return _error_response(request_id, INVALID_PARAMS, "Invalid params: expected an object")
        if not has_id:
            self._handle_notification(method)
            return None
        try:
            result = await self._dispatch(method, params or {})
        except _RpcError as exc:
            return _error_response(request_id, exc.code, exc.message)
        except Exception as exc:
            _LOGGER.exception("MCP %s failed: %s", method, exc)
            return _error_response(
                request_id, INTERNAL_ERROR, f"Internal error: {type(exc).__name__}"
            )
        return _result_response(request_id, result)

    def _handle_notification(self, method: str) -> None:
        if method == "notifications/initialized":
            self._initialized = True
        elif method == "notifications/cancelled":
            # 单进程顺序处理请求，没有可取消的在途调用；记一条日志即可。
            _LOGGER.info("MCP client sent notifications/cancelled (ignored)")

    async def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            return {
                "protocolVersion": self._protocol_version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": self._server_name, "version": self._server_version},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self._tool_descriptors()}
        if method == "tools/call":
            return await self._call_tool(params)
        raise _RpcError(METHOD_NOT_FOUND, f"Method not found: {method}")

    def _tool_descriptors(self) -> list[dict[str, Any]]:
        descriptors: list[dict[str, Any]] = []
        for schema in self._registry.schemas():
            descriptors.append(
                {
                    "name": schema.name,
                    "description": schema.description,
                    "inputSchema": _input_schema(schema.parameters),
                }
            )
        return descriptors

    async def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            raise _RpcError(INVALID_PARAMS, "Invalid params: tools/call requires a non-empty name")
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise _RpcError(INVALID_PARAMS, "Invalid params: arguments must be a JSON object")
        self._call_seq += 1
        self._turn += 1
        # 每次调用独立一轮：清掉上一轮的审批记忆（同一进程不跨调用复用授权）。
        self._executor.begin_turn(self._turn)
        context = replace(self._context, turn=self._turn, step=0)
        call = ToolCallBlock(id=f"mcp-{self._call_seq}", name=name, arguments=arguments)
        run = await self._executor.run(call, context)
        return {
            "content": await self._content_blocks(run.outcome),
            "isError": bool(run.outcome.is_error),
        }

    async def _content_blocks(self, outcome: ToolOutcome) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = [{"type": "text", "text": outcome.content}]
        for index, image in enumerate(outcome.images, start=1):
            data = await asyncio.to_thread(_read_image_bytes, image.path)
            if data is None:
                blocks.append(
                    {
                        "type": "text",
                        "text": f"[图片 {index} 不可读或超过上限：{image.path}]",
                    }
                )
                continue
            if image.caption:
                blocks.append({"type": "text", "text": image.caption})
            blocks.append(_image_block(image, data))
        return blocks


def _image_block(image: ToolImage, data: bytes) -> dict[str, Any]:
    return {
        "type": "image",
        "data": base64.b64encode(data).decode("ascii"),
        "mimeType": image.media_type,
    }


__all__ = [
    "INTERNAL_ERROR",
    "INVALID_PARAMS",
    "INVALID_REQUEST",
    "MAX_IMAGE_BYTES",
    "METHOD_NOT_FOUND",
    "PARSE_ERROR",
    "PROTOCOL_VERSION",
    "SERVER_NAME",
    "SERVER_VERSION",
    "McpServer",
]
