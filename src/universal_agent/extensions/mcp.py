"""MCP 客户端（stdio 传输）。

只实现 tools，不实现 resources / prompts：**这是刻意的范围裁剪，不是遗漏**。
当前 Runtime 的工具链路（ToolDefinition → ToolExecutor → 权限 → 结果）只吃 tools；
把 resources 硬塞进来会迫使 Agent Loop 增加第二条上下文来源，而那条链路还没有消费者。
范围写在 `TODO.md`（T-30），有真实需求时再补。

三个实现要点：

1. **JSON-RPC 按 id 配对**，不能假设响应顺序。server 可以并发处理请求，也可以主动发通知。
2. **stderr 必须有人在读**。管道写满时子进程会阻塞在 write 上，看起来像"server 卡死"，
   实际是客户端没消费它的日志。所以单独起一个 drain 任务。
3. **失败必须可归因**：启动失败 → `MCP_ERROR`；调用超时 → `MCP_TIMEOUT`；
   server 返回 error → 带 code/message 的 `MCP_ERROR`。三者对用户的含义完全不同。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from universal_agent.kernel.errors import AgentError, ErrorCode
from universal_agent.llm.types import StrictModel
from universal_agent.policy.permission import DangerLevel
from universal_agent.tools.types import ToolContext, ToolDefinition, ToolOutcome

PROTOCOL_VERSION = "2024-11-05"


class McpError(AgentError):
    code = ErrorCode.MCP_ERROR


class McpTimeout(AgentError):
    code = ErrorCode.MCP_TIMEOUT


class McpToolInfo(StrictModel):
    name: str
    description: str = ""
    input_schema: dict[str, Any]


class McpCallResult(StrictModel):
    text: str
    is_error: bool = False
    raw: dict[str, Any] = Field(default_factory=dict)


class McpStdioClient:
    def __init__(
        self,
        command: Sequence[str],
        *,
        name: str = "mcp",
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.name = name
        self._command = list(command)
        self._env = {**os.environ, **(env or {})}
        self._cwd = cwd
        self._timeout = timeout_s
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._stderr_drain: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._write_lock = asyncio.Lock()
        self._closed = False
        self.stderr_tail: list[str] = []

    # —— 生命周期 ——

    async def start(self) -> None:
        if self._proc is not None:
            return
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self._command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._env,
                cwd=self._cwd,
            )
        except OSError as exc:
            raise McpError(
                f"failed to start MCP server {self.name}: {exc}",
                details={"command": self._command},
                cause=exc,
            ) from exc
        self._reader = asyncio.create_task(self._read_loop())
        self._stderr_drain = asyncio.create_task(self._drain_stderr())

        await self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "universal-agent", "version": "0.1"},
            },
        )
        await self._notify("notifications/initialized", {})

    async def close(self) -> None:
        self._closed = True
        for future in self._pending.values():
            if not future.done():
                future.cancel()
        self._pending.clear()
        for task in (self._reader, self._stderr_drain):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:  # pragma: no cover - 不听话的 server
                proc.kill()
        if proc.stdin is not None:
            with contextlib.suppress(Exception):
                proc.stdin.close()

    async def __aenter__(self) -> McpStdioClient:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    # —— 协议 ——

    async def list_tools(self) -> list[McpToolInfo]:
        result = await self._request("tools/list", {})
        tools = result.get("tools")
        if not isinstance(tools, list):
            raise McpError(f"tools/list returned no tools array: {result}")
        infos: list[McpToolInfo] = []
        for raw in tools:
            if not isinstance(raw, dict):
                continue
            schema = raw.get("inputSchema")
            infos.append(
                McpToolInfo(
                    name=str(raw.get("name", "")),
                    description=str(raw.get("description", "")),
                    input_schema=schema
                    if isinstance(schema, dict)
                    else {"type": "object", "properties": {}},
                )
            )
        return infos

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> McpCallResult:
        result = await self._request("tools/call", {"name": name, "arguments": arguments})
        blocks = result.get("content")
        texts: list[str] = []
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict) and block.get("type") == "text":
                    texts.append(str(block.get("text", "")))
                elif isinstance(block, dict):
                    # 图片/资源等非文本块：给出类型标记而不是静默丢弃。
                    texts.append(f"[{block.get('type', 'unknown')} content omitted]")
        return McpCallResult(
            text="\n".join(texts) or "(empty result)",
            is_error=bool(result.get("isError", False)),
            raw=result,
        )

    async def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._require_proc()
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        await self._write(payload)
        try:
            response = await asyncio.wait_for(future, timeout=self._timeout)
        except TimeoutError as exc:
            self._pending.pop(request_id, None)
            raise McpTimeout(
                f"MCP {self.name}: {method} timed out after {self._timeout}s",
                details={"method": method},
            ) from exc
        finally:
            self._pending.pop(request_id, None)
        if "error" in response and response["error"] is not None:
            error = response["error"]
            message = error.get("message") if isinstance(error, dict) else str(error)
            raise McpError(
                f"MCP {self.name}: {method} failed: {message}",
                details={"method": method, "server_error": error},
            )
        result = response.get("result")
        return result if isinstance(result, dict) else {}

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def _write(self, payload: dict[str, Any]) -> None:
        proc = self._require_proc()
        if proc.stdin is None:  # pragma: no cover - 由 _require_proc 保证
            raise McpError(f"MCP {self.name}: stdin is closed")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                proc.stdin.write(data)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise McpError(
                    f"MCP {self.name}: server closed the pipe",
                    details={"stderr": "\n".join(self.stderr_tail[-5:])},
                    cause=exc,
                ) from exc

    async def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:  # pragma: no cover
            return
        while True:
            line = await proc.stdout.readline()
            if not line:
                self._fail_pending("server closed stdout")
                return
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except json.JSONDecodeError:
                # server 往 stdout 打了日志：不算协议错误，留着排查。
                self.stderr_tail.append(f"[stdout] {text[:200]}")
                continue
            if "id" in message and ("result" in message or "error" in message):
                future = self._pending.get(int(message["id"])) if isinstance(message["id"], int) else None
                if future is not None and not future.done():
                    future.set_result(message)
            # server → client 的请求（sampling 等）当前不支持，直接忽略而不是崩掉。

    async def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:  # pragma: no cover
            return
        while True:
            line = await proc.stderr.readline()
            if not line:
                return
            self.stderr_tail.append(line.decode("utf-8", errors="replace").rstrip())
            if len(self.stderr_tail) > 200:
                del self.stderr_tail[:100]

    def _fail_pending(self, reason: str) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(McpError(f"MCP {self.name}: {reason}"))

    def _require_proc(self) -> asyncio.subprocess.Process:
        if self._proc is None or self._closed:
            raise McpError(f"MCP server {self.name} is not running")
        return self._proc


class McpToolArgs(BaseModel):
    """MCP 工具的参数由 server 自己校验，这里只做透传。

    `extra="allow"` 是必要的：schema 由 server 给，我们不该复制一份可能过期的副本。
    """

    model_config = ConfigDict(extra="allow")


def build_tool_definitions(
    client: McpStdioClient,
    tools: Sequence[McpToolInfo],
    *,
    prefix: str | None = None,
) -> list[ToolDefinition]:
    namespace = prefix or client.name
    definitions: list[ToolDefinition] = []
    for info in tools:
        definitions.append(_tool_for(client, info, namespace))
    return definitions


def _tool_for(client: McpStdioClient, info: McpToolInfo, namespace: str) -> ToolDefinition:
    original = info.name

    async def handler(ctx: ToolContext, args: McpToolArgs) -> ToolOutcome:
        payload = args.model_dump()
        result = await client.call_tool(original, payload)
        return ToolOutcome(
            content=result.text,
            is_error=result.is_error,
            code=str(ErrorCode.MCP_ERROR) if result.is_error else None,
        )

    return ToolDefinition(
        name=f"{namespace}_{original}",
        description=info.description or f"MCP tool {original} from {client.name}",
        args_model=McpToolArgs,
        handler=handler,
        # 外部工具的副作用无法判断，按 EXEC 处理：宁可多问一次。
        danger=DangerLevel.EXEC,
        concurrency_safe=False,
        parameters=info.input_schema,
        source=f"mcp:{client.name}",
    )


def python_server(script: str, *args: str, name: str = "mcp") -> McpStdioClient:
    """用当前解释器跑一个 Python 写的 MCP server（测试与内置 server 的通用装配方式）。"""
    return McpStdioClient([sys.executable, script, *args], name=name)
