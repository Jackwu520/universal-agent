"""MCP 客户端（stdio 传输）。

只实现 tools，不实现 resources / prompts：**这是刻意的范围裁剪，不是遗漏**。
当前 Runtime 的工具链路（ToolDefinition → ToolExecutor → 权限 → 结果）只吃 tools；
把 resources 硬塞进来会迫使 Agent Loop 增加第二条上下文来源，而那条链路还没有消费者。
范围写在 `TODO.md`（T-30），有真实需求时再补。

四个实现要点：

1. **JSON-RPC 按 id 配对**，不能假设响应顺序。server 可以并发处理请求，也可以主动发通知。
2. **stderr 必须有人在读**。管道写满时子进程会阻塞在 write 上，看起来像"server 卡死"，
   实际是客户端没消费它的日志。所以单独起一个 drain 任务。
3. **失败必须可归因**：启动失败 → `MCP_ERROR`；调用超时 → `MCP_TIMEOUT`；
   server 返回 error → 带 code/message 的 `MCP_ERROR`。三者对用户的含义完全不同。
4. **非文本内容块不能丢**。`tools/call` 的 `content` 是一个块数组，MCP 允许里面放
   `image`（base64）而不只是 `text`。静默把图变成一句"image content omitted"
   是最坏的处理方式：模型会照着这句话继续推理，却不知道自己其实没看到画面。
   所以图片必须经 `ImageSink` 落到磁盘、变成 `ToolImage`，让下游的
   `openai_compat` 真的把它发出去——见 `_materialize_images`。

## 参数校验（`inputSchema` 是不可信输入）

server 给的 `inputSchema` 不能只当说明书：它和 Connector 的 `parameters` 一样是**契约**，
但来自外部进程，必须先按不可信输入处理再拿来校验：

- 编译复用 `external_apis.parameter_schema`（方言白名单、只允许同文档 `$ref`、空
  `referencing.Registry` 摘掉取指器、错误只带路径与关键字）。未声明方言按 Draft
  2020-12；不支持的方言直接拒绝；缺失或非对象的 `inputSchema` **不**用宽松的
  `{"type": "object", "properties": {}}` 顶替。
- `nullable` 是 OpenAPI 的写法，不是标准 JSON Schema。MCP 传 `nullable_compat=False`：
  `nullable` 只当未知注解忽略，不改变校验语义（Connector 仍保留它的兼容策略）。
- 校验发生在每个工具自己的 `args_model` 的 before-validator 里，也就是 `ToolExecutor`
  既有的两次 `model_validate()`：非法参数在 `tools/call` 发出前就被拒绝。
- **工具级故障隔离**：一个工具的 Schema 编译失败只淘汰它自己并记一条脱敏警告，其他
  合法工具照常注册；不把坏 Schema 静默降级成透传。全部工具都不可用时注册零个工具并
  记 ERROR，而不是假装 server 提供了空参数工具。

## 关于"成功"

MCP 的 `isError=false` 只表示**服务端没有报错**，不表示副作用真的发生了。
`tools/call` 的返回值里没有任何"效果断言"的位置（PhoneMCP 的 `tap_element`
在点错地方时照样返回 `{"status": "success"}`）。所以这里**不编造** `ActionResult`：
编一个 `SUCCEEDED` 等于把"我不知道"包装成"我确认了"。缺的验证由描述里的提示
（`DEFAULT_NOTE`）交给模型自己补——它该去调观察类工具复核。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from pydantic import BaseModel, ConfigDict, Field

from universal_agent.kernel.errors import (
    AgentError,
    ErrorCode,
)
from universal_agent.mcp.protocol import (
    JSONRPC_VERSION,
    PROTOCOL_VERSION,
    strip_drive_leading_slash,
)
from universal_agent.model.types import StrictModel
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.parameter_schema import (
    ParameterSchemaError,
    checked_args_model,
)
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolImage,
    ToolOutcome,
)

_LOGGER = logging.getLogger(__name__)

# `tools/list` 的分页上限。不是为了性能：是为了拦住"server 每页都返回同一个 cursor"
# 这种会让客户端死循环的协议实现 bug。
_MAX_TOOL_PAGES = 20

# 单条 stdio 消息的上限。`asyncio` 的 StreamReader 默认只有 64 KiB，而 MCP 的
# 响应是**一行 JSON**：截图类工具把整张图的 base64 塞在 `content` 里，一条线
# 几百 KB 到几十 MB 很正常。默认上限会让 `readline()` 直接抛 ValueError
# （内部是 LimitOverrunError），读循环死掉、调用方只能等到超时——所以这里按
# "够放下整屏截图"来设，不是按文本。
_STDIO_LINE_LIMIT = 64 * 1024 * 1024

# 每个外部 MCP 工具的描述后面都会跟这一句。它值这几个 token，因为它的缺席会让
# 模型把"调用没报错"当成"事情做成了"——而这正是手机控制里最常见的失败形态。
#
# 写得短是**有意的**：这句话会出现在**每一个** MCP 工具的描述里，14 个工具就是
# 14 份。第一版写了 90 字，实测每个 server 固定吃掉约 1200 token（每轮都付），
# 其中一半是这 14 份重复的提醒。信息量不变的前提下压到 40 字。
DEFAULT_NOTE = "（外部工具：成功仅代表没报错，不代表副作用生效；要确认请用观察工具复核）"

# 图片落盘的责任在调用方（`product` 层）：`extensions` 不该知道附件目录在哪，
# 也不该 import `worlds`（分层守卫会红）。所以这里只要一个函数。
# 契约：拿到原始字节与 mime，**重新编码成模型友好的尺寸**后落盘，返回可直接用的
# `ToolImage`（path 必须是绝对路径，下游的 LLM 适配器不知道工作区在哪）。
ImageSink = Callable[[bytes, str], ToolImage]

# 允许传给 MCP 子进程的环境变量。基准是"让一个普通 Python 进程能跑起来"：
# 可执行文件搜索路径、系统目录、临时目录、家目录、区域设置。
# **不含任何名字里带 KEY / TOKEN / SECRET 的变量**——这是刻意漏掉的，
# 不是没想到。要更多就开 `inherit_env`，那是配置里一次明确的选择。
_SAFE_ENV_KEYS = frozenset(
    {
        "PATH",
        "PATHEXT",
        "COMSPEC",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "TEMP",
        "TMP",
        "TMPDIR",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "OS",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "PYTHONPATH",
    }
)


class McpError(AgentError):
    code = ErrorCode.MCP_ERROR


class McpTimeout(AgentError):
    code = ErrorCode.MCP_TIMEOUT


class McpToolInfo(StrictModel):
    name: str
    description: str = ""
    # `None` 表示 server 没有给出可用的 inputSchema（缺失或不是 JSON 对象）。**不再**用
    # `{"type": "object", "properties": {}}` 顶替：那会把"server 说错了"静默变成
    # "所有参数都放行"，而参数校验必须 fail-closed（构建期淘汰该工具）。
    input_schema: dict[str, Any] | None = None
    # `list_tools` 发现的形状问题，供构建期给出脱敏诊断（只含类型名，不含内容）。
    schema_problem: str | None = None


class McpImagePayload(StrictModel):
    """`content` 数组里的一个 `image` 块。

    字段名按 MCP 规范：`data` 是 base64 字符串（不是字节），`mimeType` 是服务端的自述。
    这里**保留 base64 不提前解码**，理由只有一条：解码后是 `bytes`，而 `bytes` 进不了
    `StrictModel`、进不了 JSONL、也进不了日志。落盘时再解码，错误也在那一层归因。
    """

    media_type: str = "image/jpeg"
    data_b64: str


class McpCallResult(StrictModel):
    text: str
    is_error: bool = False
    raw: dict[str, Any] = Field(default_factory=dict)
    # 与 `text` 并列而不是嵌在 `text` 里：图片是"另一种证据"，不是一段字符串。
    images: list[McpImagePayload] = Field(default_factory=list)


class McpStdioClient:
    def __init__(
        self,
        command: Sequence[str],
        *,
        name: str = "mcp",
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        timeout_s: float = 30.0,
        inherit_env: bool = False,
    ) -> None:
        self.name = name
        self._command = list(command)
        # 默认**不**全量继承父进程环境：那等于把 `OPENAI_API_KEY`、`UA_HA_TOKEN`
        # 这些密钥白送给一个第三方进程看。改成一个"够让普通进程跑起来"的白名单，
        # 需要更多变量的 server 显式打开 `inherit_env`——把风险写进配置，而不是藏起来。
        #
        # `env` 仍可引用父进程的变量（`${PATH}`）：否则"给我加一个目录到 PATH"
        # 这种最常见的需求就只能靠改客户端代码。配置是数据，不该逼人改代码。
        base = (
            dict(os.environ)
            if inherit_env
            else {k: v for k, v in os.environ.items() if k.upper() in _SAFE_ENV_KEYS}
        )
        self._env = {**base, **{k: _expand_env(v) for k, v in (env or {}).items()}}
        self._cwd = cwd
        self._timeout = timeout_s
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._stderr_drain: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._write_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._closed = False
        # 供管理面诊断的生命周期状态；只由 start()/close() 迁移，不调用模型。
        self._state = "stopped"  # stopped|starting|ready|failed|stopping
        # 在途 tools/call 计数：热禁用时先停止准入、有界等待，再关子进程。
        self._active_requests = 0
        self._idle = asyncio.Condition()
        self.stderr_tail: list[str] = []

    # —— 生命周期 ——

    def state(self) -> str:
        """供管理面诊断：`stopped`/`starting`/`ready`/`failed`/`stopping` 之一。"""
        return self._state

    async def wait_idle(self, timeout_s: float) -> bool:
        """有界等待在途 `tools/call` 收敛；超时返回 False，不替调用方取消请求。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout_s)
        async with self._idle:
            while self._active_requests:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return False
                try:
                    await asyncio.wait_for(self._idle.wait(), remaining)
                except TimeoutError:
                    return False
        return True

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._state == "ready":
                return
            if self._state in {"starting", "stopping"}:
                raise McpError(f"MCP server {self.name} is {self._state}, cannot start")
            # `start()` 必须能撤销 `close()`：允许"关掉再开"是连接类对象的常识，
            # 而 `_closed` 一旦置真就再没人清，会让重启后的第一次调用报"is not running"。
            self._closed = False
            self._state = "starting"
            try:
                # Windows 下 node.exe / cmd.exe 子进程默认弹黑色控制台窗口，
                # 桌面版双击启动时会闪一堆黑框；CREATE_NO_WINDOW 只隐藏窗口，
                # stdio 管道照常工作（stderr 仍由 _drain_stderr 收集）。
                popen_kwargs: dict[str, object] = {}
                if os.name == "nt":
                    popen_kwargs["creationflags"] = getattr(
                        subprocess, "CREATE_NO_WINDOW", 0
                    )
                self._proc = await asyncio.create_subprocess_exec(
                    *self._command,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=_STDIO_LINE_LIMIT,
                    env=self._env,
                    cwd=self._cwd,
                    **popen_kwargs,
                )
            except OSError as exc:
                self._state = "failed"
                raise McpError(
                    f"failed to start MCP server {self.name}: {exc}",
                    details={"command": self._command},
                    cause=exc,
                ) from exc
            self._reader = asyncio.create_task(self._read_loop())
            self._stderr_drain = asyncio.create_task(self._drain_stderr())

            try:
                await self._request(
                    "initialize",
                    {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "universal-agent", "version": "0.1"},
                    },
                )
                await self._notify("notifications/initialized", {})
            except BaseException:
                # 初始化失败不能留下子进程；状态单独标 failed，供管理面诊断。
                await self._close_unlocked()
                self._state = "failed"
                raise
            self._state = "ready"

    async def close(self) -> None:
        async with self._lifecycle_lock:
            if self._state not in {"stopped", "failed"}:
                self._state = "stopping"
            await self._close_unlocked()
            self._state = "stopped"

    async def _close_unlocked(self) -> None:
        self._closed = True
        for future in self._pending.values():
            if not future.done():
                future.cancel()
        self._pending.clear()
        for attr in ("_reader", "_stderr_drain"):
            task = getattr(self, attr)
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
            setattr(self, attr, None)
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
                await proc.wait()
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
        """列出工具，跟随 `nextCursor` 翻完所有页。

        分页不是可选项：MCP 规范里 `tools/list` 的 `nextCursor` 由 server 决定给不给，
        但一旦给了，客户端只看第一页就会**少装工具**——现象是"模型说它没有那个能力"，
        而且只在工具多的 server 上出现，极难复现。
        """
        infos: list[McpToolInfo] = []
        cursor: str | None = None
        for _ in range(_MAX_TOOL_PAGES):
            params: dict[str, Any] = {} if cursor is None else {"cursor": cursor}
            result = await self._request("tools/list", params)
            tools = result.get("tools")
            if not isinstance(tools, list):
                raise McpError(f"tools/list returned no tools array: {result}")
            for raw in tools:
                if not isinstance(raw, dict):
                    continue
                name = str(raw.get("name", ""))
                description = str(raw.get("description", ""))
                if "inputSchema" not in raw:
                    infos.append(
                        McpToolInfo(
                            name=name,
                            description=description,
                            schema_problem="inputSchema is missing",
                        )
                    )
                    continue
                schema = raw.get("inputSchema")
                if not isinstance(schema, dict):
                    infos.append(
                        McpToolInfo(
                            name=name,
                            description=description,
                            schema_problem=(
                                f"inputSchema must be a JSON object, got {type(schema).__name__}"
                            ),
                        )
                    )
                    continue
                infos.append(McpToolInfo(name=name, description=description, input_schema=schema))
            next_cursor = result.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor:
                return infos
            if next_cursor == cursor:
                # cursor 没推进：继续翻就是死循环，而"少装几个工具"是可接受的下限。
                raise McpError(
                    f"MCP {self.name}: tools/list 返回了与上一页相同的 cursor {cursor!r}",
                    details={"tools_seen": len(infos)},
                )
            cursor = next_cursor
        raise McpError(
            f"MCP {self.name}: tools/list 超过 {_MAX_TOOL_PAGES} 页仍未结束",
            details={"tools_seen": len(infos)},
        )

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> McpCallResult:
        """调用一个工具，把 `content` 块数组拆成"文本 + 图片"两部分。

        分块处理的规则：**任何块都不许变成空**。文本原样收；图片连同 base64 收进
        `images`，同时在文本里留一行尺寸说明（下游若因配置缺失拿不到图，那一行就是
        唯一能说明"这里本来有张图"的证据）；其它块类型留个类型标记而不是静默丢弃。
        """
        result = await self._request(
            "tools/call", {"name": name, "arguments": arguments}, timeout_s=timeout_s
        )
        blocks = result.get("content")
        texts: list[str] = []
        images: list[McpImagePayload] = []
        if isinstance(blocks, list):
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "text":
                    texts.append(str(block.get("text", "")))
                elif kind == "image":
                    data = block.get("data")
                    if not isinstance(data, str) or not data:
                        texts.append("[image content with no data]")
                        continue
                    media_type = str(block.get("mimeType") or "image/jpeg")
                    images.append(McpImagePayload(media_type=media_type, data_b64=data))
                    # base64 长度 → 原始字节数（4:3 关系，末尾 padding 的误差在 1 字节内）。
                    approx = len(data) * 3 // 4
                    texts.append(f"[图片 {len(images)}：{media_type}，约 {approx / 1024:.0f} KB]")
                elif kind == "resource":
                    resource = block.get("resource")
                    inline = resource.get("text") if isinstance(resource, dict) else None
                    if isinstance(inline, str):
                        texts.append(inline)
                    else:
                        uri = resource.get("uri") if isinstance(resource, dict) else "?"
                        texts.append(f"[resource content omitted: {uri}]")
                else:
                    texts.append(f"[{kind or 'unknown'} content omitted]")
        return McpCallResult(
            text="\n".join(texts) or "(empty result)",
            is_error=bool(result.get("isError", False)),
            raw=result,
            images=images,
        )

    async def _request(
        self, method: str, params: dict[str, Any], *, timeout_s: float | None = None
    ) -> dict[str, Any]:
        self._require_proc()
        self._active_requests += 1
        try:
            self._next_id += 1
            request_id = self._next_id
            future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            self._pending[request_id] = future
            payload = {
                "jsonrpc": JSONRPC_VERSION,
                "id": request_id,
                "method": method,
                "params": params,
            }
            await self._write(payload)
            # 每个请求的等待窗口可以单独给：`initialize` 要求秒回，而 `screencap + 上传`
            # 这类调用本来就要几秒。共用一个值只有两种结局——要么正常调用被误判超时，
            # 要么把控制面命令的失败拖到几十秒才暴露。
            window = self._timeout if timeout_s is None else timeout_s
            try:
                response = await asyncio.wait_for(future, timeout=window)
            except TimeoutError as exc:
                self._pending.pop(request_id, None)
                # 告诉 server 别再做了。MCP 允许客户端取消，不发的话服务端那个
                # `tap_element` 会在我们超时重试**之后**才真正执行——同一次点击发生两次，
                # 而且第二次没人看得到。这条通知是"不要重复副作用"的唯一手段。
                with contextlib.suppress(Exception):
                    await self._notify(
                        "notifications/cancelled",
                        {"requestId": request_id, "reason": f"timeout after {window}s"},
                    )
                raise McpTimeout(
                    f"MCP {self.name}: {method} timed out after {window}s",
                    details={"method": method, "timeout_s": window},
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
        finally:
            self._active_requests -= 1
            async with self._idle:
                self._idle.notify_all()

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        await self._write({"jsonrpc": JSONRPC_VERSION, "method": method, "params": params})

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
            try:
                line = await proc.stdout.readline()
            except ValueError:
                # 单行超过 `_STDIO_LINE_LIMIT`：StreamReader 没法继续读这条线，但
                # 连接未必坏。当前所有等待中的请求必须立刻失败，不能挂到各自超时。
                self._fail_pending(f"stdout 单条消息超过 {_STDIO_LINE_LIMIT} 字节上限，无法解析")
                return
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
                future = (
                    self._pending.get(int(message["id"]))
                    if isinstance(message["id"], int)
                    else None
                )
                if future is not None and not future.done():
                    future.set_result(message)
            # server → client 的请求（sampling 等）当前不支持，直接忽略而不是崩掉。

    async def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:  # pragma: no cover
            return
        while True:
            try:
                line = await proc.stderr.readline()
            except ValueError:
                # stderr 里出现超长行时放弃继续采集即可，诊断尾部不是主通道。
                return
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
    """MCP 工具入参的公开兼容别名（`extra="allow"` 透传模型）。

    实际注册的 MCP 工具早已改由 `_checked_model_for` 按 server 的 `inputSchema`
    动态编译受校验的 args_model（见 `test_mcp_parameters.py`）；这个类不再参与
    执行路径，只为仍从本模块导入它的外部调用方与文档保留原有公开名与宽松语义。
    """

    model_config = ConfigDict(extra="allow")


def _checked_model_for(info: McpToolInfo, *, client_name: str, model_name: str) -> type[Any]:
    """编译一个工具的 `inputSchema` 并绑定成受校验的 `args_model`。

    失败抛 `ParameterSchemaError`：这是一个工具自己的配置问题，由
    `build_tool_definitions` 做工具级隔离，不影响其他工具。
    """
    if info.schema_problem is not None:
        raise ParameterSchemaError(info.schema_problem)
    schema = info.input_schema
    if schema is None:
        raise ParameterSchemaError("inputSchema is missing")
    _require_object_root(schema)
    tool = f"mcp:{client_name}.{info.name}"
    try:
        return checked_args_model(
            model_name,
            schema,
            tool=tool,
            # MCP 用标准 JSON Schema；`nullable` 是 OpenAPI 写法，不在这里翻译。
            nullable_compat=False,
        )
    except ParameterSchemaError:
        raise
    except RecursionError as exc:
        # 外部 Schema 可能嵌套到触发递归上限：淘汰这个工具，不让启动整个炸掉。
        raise ParameterSchemaError("inputSchema is nested too deeply to compile") from exc
    except Exception as exc:
        # 其余意外也只报类型名，不把 Schema 内容/内部细节带进诊断。
        raise ParameterSchemaError(
            f"inputSchema could not be compiled ({type(exc).__name__})"
        ) from exc


def _require_object_root(schema: Mapping[str, Any]) -> None:
    """检查 inputSchema 的根结构必须能接受 JSON 对象（tools/call 的 arguments 是对象）。"""
    declared = schema.get("type")
    if declared is None:
        # 没写 type 的 Schema（如 `{}`、只写 properties/$defs）是合法的；
        # 参数本身被 ToolCallBlock 保证为对象，交给后面的校验即可。
        return
    if isinstance(declared, str):
        if declared == "object":
            return
    elif isinstance(declared, list):
        if "object" in declared:
            return
    else:
        # 不是合法的 type 写法：交给 check_schema 报更具体的错。
        return
    raise ParameterSchemaError("inputSchema root type must be 'object'")


def _diagnostic(message: str) -> str:
    """把诊断压成单行并限长：server 的字符串不该伪造日志行或撑爆日志。"""
    flat = " ".join(message.split())
    return flat if len(flat) <= 300 else f"{flat[:300]}…"


def _file_uri_path(uri: str) -> Path | None:
    """把 file:// URI 转成本地路径；UNC / 非 file 一律拒绝。"""
    parsed = urlparse(uri)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return None
    raw = unquote(parsed.path)
    # Windows 的 file:///E:/x 会多一个前导斜杠，去掉它才是真实盘符路径。
    # 这里保留客户端更严格的盘符形态校验，公共函数只负责去前导斜杠本身。
    if re.match(r"^/[A-Za-z]:[/\\]", raw):
        raw = strip_drive_leading_slash(raw)
    return Path(raw)


def _within_roots(path: Path, roots: Sequence[str]) -> bool:
    resolved = path.resolve()
    for root in roots:
        allowed = Path(root).expanduser().resolve()
        try:
            if resolved.is_relative_to(allowed):
                return True
        except AttributeError:  # Python < 3.9 的兜底；当前环境用不到，但兼容不花钱。
            if str(resolved).startswith(str(allowed) + os.sep):
                return True
    return False


def _guard_mcp_payload(
    payload: Mapping[str, Any],
    *,
    allowed_uri_roots: Sequence[str],
    allow_remote_uris: bool,
) -> ToolOutcome | None:
    """外部工具发出前的资源边界检查。

    只做一件事：URI 类参数不得越界。它不判断命令语义、不替代权限档位——那是
    `ToolExecutor` 的职责。这里挡的是“MCP server 自己不认工作区边界”的情况。
    """
    for value in payload.values():
        if not isinstance(value, str):
            continue
        lowered = value.lower()
        if lowered.startswith("file://"):
            path = _file_uri_path(value)
            if not allowed_uri_roots or path is None or not _within_roots(path, allowed_uri_roots):
                return ToolOutcome(
                    content=f"外部工具资源越界：file:// 路径不在允许的根目录内：{value}",
                    is_error=True,
                    code=str(ErrorCode.TOOL_DENIED),
                )
        elif lowered.startswith(("http://", "https://", "data:")) and not allow_remote_uris:
            return ToolOutcome(
                content=f"外部工具资源越界：该服务未开启远程 URI：{value}",
                is_error=True,
                code=str(ErrorCode.TOOL_DENIED),
            )
    return None


def build_tool_definitions(
    client: McpStdioClient,
    tools: Sequence[McpToolInfo],
    *,
    prefix: str | None = None,
    image_sink: ImageSink | None = None,
    note: str | None = None,
    description_overrides: Mapping[str, str] | None = None,
    danger: DangerLevel = DangerLevel.EXEC,
    danger_by_tool: Mapping[str, DangerLevel] | None = None,
    world: str | None = None,
    timeout_s: float | None = None,
    allowed_uri_roots: Sequence[str] | None = None,
    allow_remote_uris: bool = False,
    admission_check: Callable[[], bool] | None = None,
) -> list[ToolDefinition]:
    namespace = prefix or client.name
    roots = tuple(allowed_uri_roots or ())
    definitions: list[ToolDefinition] = []
    for info in tools:
        try:
            definition = _tool_for(
                client,
                info,
                namespace,
                image_sink=image_sink,
                note=note,
                description_override=(description_overrides or {}).get(info.name),
                danger=(danger_by_tool or {}).get(info.name, danger),
                world=world,
                timeout_s=timeout_s,
                allowed_uri_roots=roots,
                allow_remote_uris=allow_remote_uris,
                admission_check=admission_check,
            )
        except ParameterSchemaError as exc:
            # 工具级故障隔离：坏 Schema 只淘汰它自己，其他合法工具照常可用。
            # 绝不把非法 Schema 静默降级成透传模型。
            _LOGGER.warning(
                "MCP %s: 跳过工具 %r（inputSchema 不可用）：%s",
                client.name,
                info.name,
                _diagnostic(str(exc)),
            )
            continue
        definitions.append(definition)
    if tools and not definitions:
        # 全部不可用时要明确反映现实：注册零个工具，而不是假装有一个空参数工具。
        _LOGGER.error("MCP %s: 所有工具均因 inputSchema 不可用而被跳过", client.name)
    return definitions


def _tool_for(
    client: McpStdioClient,
    info: McpToolInfo,
    namespace: str,
    *,
    image_sink: ImageSink | None = None,
    note: str | None = None,
    description_override: str | None = None,
    danger: DangerLevel = DangerLevel.EXEC,
    world: str | None = None,
    timeout_s: float | None = None,
    allowed_uri_roots: Sequence[str] = (),
    allow_remote_uris: bool = False,
    admission_check: Callable[[], bool] | None = None,
) -> ToolDefinition:
    original = info.name
    # 工具已经叫 `phone_tap` 又配了 prefix=phone 时不要再叠一层：`phone_phone_tap`
    # 除了让模型多读三个字符之外没有任何作用。
    base = original if original.startswith(f"{namespace}_") else f"{namespace}_{original}"
    args_model = _checked_model_for(info, client_name=client.name, model_name=f"{base}Args")
    suffix = "" if note == "" else (note or DEFAULT_NOTE)
    # override 只替换上游描述正文；安全边界 suffix 始终照常追加，不受影响。
    description = (
        description_override or info.description or f"MCP tool {original} from {client.name}"
    )
    if suffix:
        description = f"{description}\n\n{suffix}"

    async def handler(ctx: ToolContext, args: Any) -> ToolOutcome:
        # 热禁用时先撤准入：即使上一轮已经把工具快照带进提示词，真正调用也会被拒绝。
        # 这是比"从注册表摘掉"更靠内的一层门，不给在途 turn 留后门。
        if admission_check is not None and not admission_check():
            return ToolOutcome(
                content=f"MCP server {client.name} 已禁用，工具调用被拒绝",
                is_error=True,
                code=str(ErrorCode.TOOL_DENIED),
            )
        payload = args.model_dump()
        denied = _guard_mcp_payload(
            payload,
            allowed_uri_roots=allowed_uri_roots,
            allow_remote_uris=allow_remote_uris,
        )
        if denied is not None:
            return denied
        result = await client.call_tool(original, payload, timeout_s=timeout_s)
        images, notes = _materialize_images(result.images, image_sink)
        return ToolOutcome(
            content="\n".join([result.text, *notes]) if notes else result.text,
            is_error=result.is_error,
            code=str(ErrorCode.MCP_ERROR) if result.is_error else None,
            images=images,
            # 刻意不填 `action`：MCP 不提供效果断言，编一个状态比留空更危险。
        )

    return ToolDefinition(
        name=base,
        description=description,
        args_model=args_model,
        handler=handler,
        # 外部工具的副作用无法判断，按 EXEC 处理：宁可多问一次。
        danger=danger,
        concurrency_safe=False,
        # 执行器的看门狗要比客户端自己的等待窗口**松一点**：让"超时"先由
        # `McpTimeout` 报出来（带 method 与服务端 stderr 尾巴），而不是被执行器
        # 一刀切成"工具超时"——后者丢掉了全部归因信息。
        timeout_s=(timeout_s + 5.0) if timeout_s is not None else None,
        # 原样保留 server 给的 Schema：模型看到的与校验用的是同一份，不裁剪、不改写。
        parameters=info.input_schema,
        source=f"mcp:{client.name}",
        world=world,
        requires_external_authorization=True,
    )


def _materialize_images(
    payloads: Sequence[McpImagePayload], sink: ImageSink | None
) -> tuple[list[ToolImage], list[str]]:
    """把 MCP 的图片块变成能真的发出去的 `ToolImage`，并把失败写成文本。

    三种失败都必须**出现在结果里**而不是日志里，原因一样：模型不知道就等于它以为图看过了。
    没有 `sink`（例如测试里只关心文本）时也一样——空列表 + 一句说明，绝不沉默。
    """
    if not payloads:
        return [], []
    if sink is None:
        return [], [
            f"[服务端返回了 {len(payloads)} 张图片，但当前没有配置图片落盘通道，"
            "这些图片无法展示；请不要根据它们推测画面内容]"
        ]
    images: list[ToolImage] = []
    notes: list[str] = []
    for index, payload in enumerate(payloads, start=1):
        try:
            data = base64.b64decode(payload.data_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            notes.append(f"[第 {index} 张图片的 base64 无法解码：{type(exc).__name__}]")
            continue
        try:
            images.append(sink(data, payload.media_type))
        except Exception as exc:
            notes.append(
                f"[第 {index} 张图片（{payload.media_type}，{len(data)} 字节）未能落盘，"
                f"无法展示：{exc}]"
            )
    return images, notes


class McpServerSpec(StrictModel):
    """一个 MCP server 的声明式配置（`UA_MCP_SERVERS_FILE` 的每一项）。

    为什么是声明而不是"每个 server 写一个 Python 类"：与 `ConnectorSpec` 同理——
    配置能被 diff、能被用户改、能带环境变量。真需要代码逻辑的 server 应该自己是个进程。

    `include` / `exclude` 不是过滤器洁癖：一个手机 MCP server 往往同时提供
    `ocr_text`（要 PaddleOCR）、`input_text`（要推 dex 到设备）这类**环境依赖很重**
    的工具。全量注册的结果是模型挑中一个必然失败的工具、然后编造成功。
    宁可少给它两个，让它用能用的那个。
    """

    name: str
    command: list[str]
    # 默认不注册：外部工具的真实权限边界由配置显式确认，不能靠“装了就能用”。
    enabled: bool = False
    env: dict[str, str] = Field(default_factory=dict)
    # 允许子进程看到父进程的**全部**环境变量。默认关：那是把 `OPENAI_API_KEY`
    # 这类密钥白送给第三方进程。开关放在配置里，让"我要这么做"是个明确的选择。
    inherit_env: bool = False
    cwd: str | None = None
    prefix: str | None = None
    # 单次 `tools/call` 的等待窗口。截屏类调用要放宽，控制面调用要收紧。
    timeout_s: float = 60.0
    danger: DangerLevel = DangerLevel.EXEC
    # 按工具覆盖 `danger`。这不是精细化洁癖，是可用性问题：手机任务动辄十步，
    # 如果 `get_screenshot` / `list_devices` 也按 EXEC 算，ASK 模式下每步都要点一次
    # "同意"，这个通道实际上没法用；而把它们误标成 READ 又会让真正会改变设备状态的
    # 工具悄悄免审。所以只能由配置逐个点名，不能靠猜名字（`tap` / `click` 猜不准）。
    danger_by_tool: dict[str, DangerLevel] = Field(default_factory=dict)
    world: str | None = None
    # `None` = 用 `DEFAULT_NOTE`；`""` = 不加任何提示。
    note: str | None = None
    # 按工具覆盖上游返回的 description（key 是上游原始工具名，非 namespace 后的名字）。
    # 只精简措辞、不改参数 schema：上游文档常有大段示例/返回值复述，占用模型上下文。
    # 这是薄适配层——不改上游源码，`note` 安全边界仍会照常追加在后面。
    description_overrides: dict[str, str] = Field(default_factory=dict)
    include: list[str] | None = None
    exclude: list[str] = Field(default_factory=list)
    # 启动失败是否让整个 Agent 起不来。默认 False：MCP 是可选配件，
    # 与"手机没插不该让 Agent 起不来"同一个理由。
    required: bool = False
    # 资源边界薄适配：file:// 参数必须落在这些根目录内。空 = 只允许非文件 URI。
    # 这不是第二套权限系统，只是在 MCP 工具调用发出前复用一次路径/来源校验。
    allowed_uri_roots: list[str] = Field(default_factory=list)
    allow_remote_uris: bool = False
    # 允许在配置里写 `"_comment": "..."`。**这不是装饰**：StrictModel 禁未知字段，
    # 而人往 JSON 里加注释是本能反应，一次就撞 `Extra inputs are not permitted`，
    # 报错还来自 pydantic，看不出是自己手写的那行注释。
    comment: str | None = Field(default=None, alias="_comment")

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


def check_mcp_dependencies(spec: McpServerSpec) -> list[str]:
    """检查一台 MCP server 的启动依赖是否满足（只读、不启动进程、不泄露凭据值）。

    覆盖 TASK-03 要求的三类：

    - **外部程序**：`command[0]` 不在 PATH（或指定的可执行文件不存在）；
    - **配置**：`command` 为空、`cwd` 指定了不存在的目录、脚本参数指向不存在的文件；
    - **必要环境变量**：`env` 值里用 `${NAME}` 引用了父进程不存在的变量。

    返回问题描述列表（空列表 = 依赖满足）。绝不返回环境变量的值。
    """
    issues: list[str] = []
    if not spec.command or not str(spec.command[0]).strip():
        return ["配置错误：command 不能为空"]
    program = str(spec.command[0]).strip()
    if any(sep in program for sep in ("/", "\\")) or re.match(r"^[A-Za-z]:", program):
        executable = Path(program).expanduser()
        if not executable.is_file():
            issues.append(f"缺少外部程序：{program}（文件不存在）")
    elif shutil.which(program) is None:
        issues.append(f"缺少外部程序：{program}（不在 PATH 中）")
    if spec.cwd:
        cwd = Path(spec.cwd).expanduser()
        if not cwd.is_dir():
            issues.append(f"配置错误：cwd 目录不存在：{spec.cwd}")
    # 脚本型入口（node xxx.js / python xxx.py）：脚本文件本身缺失属于配置错误。
    for arg in spec.command[1:]:
        text = str(arg)
        if text.lower().endswith((".js", ".mjs", ".cjs", ".py")) and not text.startswith("-"):
            candidate = Path(text).expanduser()
            if not candidate.is_file():
                issues.append(f"配置错误：启动脚本不存在：{text}")
            break
    for key, value in spec.env.items():
        for match in _ENV_REF.finditer(value):
            name = match.group(1)
            if name in spec.env:
                continue
            if not os.environ.get(name):
                issues.append(f"缺少环境变量：{name}（由 env.{key} 引用）")
    return issues


async def load_mcp_server(
    spec: McpServerSpec,
    *,
    image_sink: ImageSink | None = None,
    admission_check: Callable[[], bool] | None = None,
) -> tuple[McpStdioClient, list[ToolDefinition]]:
    """启动一个 server 并把它暴露的工具变成 `ToolDefinition`。

    返回 client 是为了让调用方持有它：`ToolDefinition` 的 handler 闭包引用着这个
    进程，client 被回收/关闭之后所有工具立刻变成"is not running"。
    """
    client = McpStdioClient(
        spec.command,
        name=spec.name,
        env=spec.env,
        cwd=spec.cwd,
        timeout_s=spec.timeout_s,
        inherit_env=spec.inherit_env,
    )
    await client.start()
    try:
        tools = await client.list_tools()
        selected = [info for info in tools if _selected(spec, info.name)]
        definitions = build_tool_definitions(
            client,
            selected,
            prefix=spec.prefix,
            image_sink=image_sink,
            note=spec.note,
            description_overrides=spec.description_overrides,
            danger=spec.danger,
            danger_by_tool=spec.danger_by_tool,
            world=spec.world,
            timeout_s=spec.timeout_s,
            allowed_uri_roots=spec.allowed_uri_roots,
            allow_remote_uris=spec.allow_remote_uris,
            admission_check=admission_check,
        )
    except BaseException:
        # 列不出工具或构建阶段意外失败就没人会用到这个进程，留着它只是泄漏。
        await client.close()
        raise
    return client, definitions


def _selected(spec: McpServerSpec, name: str) -> bool:
    if spec.include is not None and name not in spec.include:
        return False
    return name not in spec.exclude


_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_env(value: str) -> str:
    """把 `${NAME}` 换成父进程的同名环境变量；不存在就换成空串。

    只支持这一种形式（不是通用模板引擎）：配置里需要的是"接上现有的 PATH"，
    而 `${...}` 是几乎所有平台都认识的写法，人和模型都不会写错。
    """
    return _ENV_REF.sub(lambda match: os.environ.get(match.group(1), ""), value)


def python_server(script: str, *args: str, name: str = "mcp") -> McpStdioClient:
    """用当前解释器跑一个 Python 写的 MCP server（测试与内置 server 的通用装配方式）。"""
    return McpStdioClient([sys.executable, script, *args], name=name)
