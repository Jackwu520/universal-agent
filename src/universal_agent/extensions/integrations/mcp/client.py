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
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from universal_agent.agent.intelligence.contracts.types import StrictModel
from universal_agent.agent.kernel.exceptions.errors import AgentError, ErrorCode
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolImage,
    ToolOutcome,
)
from universal_agent.security.policy.permission import DangerLevel

PROTOCOL_VERSION = "2024-11-05"

# `tools/list` 的分页上限。不是为了性能：是为了拦住"server 每页都返回同一个 cursor"
# 这种会让客户端死循环的协议实现 bug。
_MAX_TOOL_PAGES = 20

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
    input_schema: dict[str, Any]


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
        self._closed = False
        self.stderr_tail: list[str] = []

    # —— 生命周期 ——

    async def start(self) -> None:
        if self._proc is not None:
            return
        # `start()` 必须能撤销 `close()`：允许"关掉再开"是连接类对象的常识，
        # 而 `_closed` 一旦置真就再没人清，会让重启后的第一次调用报"is not running"。
        self._closed = False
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
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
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
    image_sink: ImageSink | None = None,
    note: str | None = None,
    danger: DangerLevel = DangerLevel.EXEC,
    danger_by_tool: Mapping[str, DangerLevel] | None = None,
    world: str | None = None,
    timeout_s: float | None = None,
) -> list[ToolDefinition]:
    namespace = prefix or client.name
    definitions: list[ToolDefinition] = []
    for info in tools:
        definitions.append(
            _tool_for(
                client,
                info,
                namespace,
                image_sink=image_sink,
                note=note,
                danger=(danger_by_tool or {}).get(info.name, danger),
                world=world,
                timeout_s=timeout_s,
            )
        )
    return definitions


def _tool_for(
    client: McpStdioClient,
    info: McpToolInfo,
    namespace: str,
    *,
    image_sink: ImageSink | None = None,
    note: str | None = None,
    danger: DangerLevel = DangerLevel.EXEC,
    world: str | None = None,
    timeout_s: float | None = None,
) -> ToolDefinition:
    original = info.name
    # 工具已经叫 `phone_tap` 又配了 prefix=phone 时不要再叠一层：`phone_phone_tap`
    # 除了让模型多读三个字符之外没有任何作用。
    base = original if original.startswith(f"{namespace}_") else f"{namespace}_{original}"
    suffix = "" if note == "" else (note or DEFAULT_NOTE)
    description = info.description or f"MCP tool {original} from {client.name}"
    if suffix:
        description = f"{description}\n\n{suffix}"

    async def handler(ctx: ToolContext, args: McpToolArgs) -> ToolOutcome:
        payload = args.model_dump()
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
        args_model=McpToolArgs,
        handler=handler,
        # 外部工具的副作用无法判断，按 EXEC 处理：宁可多问一次。
        danger=danger,
        concurrency_safe=False,
        # 执行器的看门狗要比客户端自己的等待窗口**松一点**：让"超时"先由
        # `McpTimeout` 报出来（带 method 与服务端 stderr 尾巴），而不是被执行器
        # 一刀切成"工具超时"——后者丢掉了全部归因信息。
        timeout_s=(timeout_s + 5.0) if timeout_s is not None else None,
        parameters=info.input_schema,
        source=f"mcp:{client.name}",
        world=world,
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
    include: list[str] | None = None
    exclude: list[str] = Field(default_factory=list)
    # 启动失败是否让整个 Agent 起不来。默认 False：MCP 是可选配件，
    # 与"手机没插不该让 Agent 起不来"同一个理由。
    required: bool = False
    # 允许在配置里写 `"_comment": "..."`。**这不是装饰**：StrictModel 禁未知字段，
    # 而人往 JSON 里加注释是本能反应，一次就撞 `Extra inputs are not permitted`，
    # 报错还来自 pydantic，看不出是自己手写的那行注释。
    comment: str | None = Field(default=None, alias="_comment")

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


async def load_mcp_server(
    spec: McpServerSpec, *, image_sink: ImageSink | None = None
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
    except BaseException:
        # 列不出工具就没人会用到这个进程，留着它只是泄漏。
        await client.close()
        raise
    selected = [info for info in tools if _selected(spec, info.name)]
    definitions = build_tool_definitions(
        client,
        selected,
        prefix=spec.prefix,
        image_sink=image_sink,
        note=spec.note,
        danger=spec.danger,
        danger_by_tool=spec.danger_by_tool,
        world=spec.world,
        timeout_s=spec.timeout_s,
    )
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
