"""Codex `app-server` 常驻连接（Agent Hub · Orca 方案）。

比起每次调用都冷启动一次 `codex exec`，这里按 Orca 的做法复用一份常驻子进程：

- 进程内按 (可执行文件, 代理环境) 复用同一个 `codex app-server`；
- 通过 stdin/stdout 的逐行 JSON-RPC 驱动：`initialize` → `initialized` →
  `thread/start`（首轮）或 `thread/resume`（续聊）→ `turn/start`；
- 服务端通知按线程 id 路由到当前回合的队列，回合结束由 `turn/completed` 收口；
- 服务端向客户端发来的请求（审批 / 追问）一律显式拒绝：UA 不代用户批准外部智能体；
- 子进程在 Windows 上剥离宿主继承的代理变量，按系统 Internet 设置重建代理，
  避免把宿主环境里已经失效的代理（例如沙箱注入的 127.0.0.1:端口）带给 Codex。

本模块只做传输与进程管理，不解析业务事件：通知 → `CliEvent` 的翻译在
`adapters.CodexAppServerTranslator`，落盘/广播在 `runner.py`。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import weakref
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

_LOGGER = logging.getLogger(__name__)

# 握手（initialize）上限：实测本机 0.4s，留足余量但别让首轮无限等。
_HANDSHAKE_TIMEOUT = 20.0
_REQUEST_TIMEOUT = 30.0
_READ_LIMIT = 8 * 1024 * 1024
_EXIT_WAIT_SECONDS = 3.0
_STDERR_TAIL_CHARS = 4000
_CLIENT_INFO: dict[str, str] = {
    "name": "universal-agent",
    "title": "Universal Agent",
    "version": "0.1",
}
# 服务端请求被拒绝时给回合队列补的通知方法名（翻译在 adapters 里）。
SERVER_REQUEST_DENIED = "ua/serverRequestDenied"
# 服务端审批请求经用户决议后的通知方法名（翻译在 adapters 里）。
SERVER_REQUEST_DECISION = "ua/serverRequestDecision"

# 每线程的服务端请求处理器：(method, params) -> 是否批准。只有审批类请求会交给它，
# 其余服务端请求仍按默认拒绝处理（不代用户批准外部智能体的任意交互请求）。
ServerRequestHandler = Callable[[str, Mapping[str, Any]], Awaitable[bool]]

# 会进入审批通道的服务端请求：v2 的 `item/*/requestApproval` 与旧式两种别名。
_APPROVAL_METHODS = frozenset({"execCommandApproval", "applyPatchApproval"})


def _is_approval_request(method: str) -> bool:
    return method.endswith("/requestApproval") or method in _APPROVAL_METHODS


class CodexAppServerError(RuntimeError):
    """app-server 协议或进程错误。"""


# —— 子进程环境（代理清理） ——


def _sanitize_proxy_env(
    environ: Mapping[str, str], *, is_windows: bool, system_proxy: str | None
) -> dict[str, str]:
    """Windows 下剥离继承的代理变量并按系统代理重建；其他平台保留宿主环境。"""
    if not is_windows:
        return dict(environ)
    env = {key: value for key, value in environ.items() if "proxy" not in key.lower()}
    if system_proxy:
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[name] = system_proxy
        env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
    return env


def _parse_windows_proxy(server: str) -> str | None:
    """把注册表 ProxyServer 值规整成 `http://host:port`；空值/无法解析返回 None。

    形如 `"127.0.0.1:7890"` 或 `"http=host:port;https=host:port"`（分协议，优先 https）。
    """
    entries: dict[str, str] = {}
    for chunk in server.split(";"):
        piece = chunk.strip()
        if not piece:
            continue
        if "=" in piece:
            name, value = piece.split("=", 1)
            entries[name.strip().lower()] = value.strip()
        else:
            entries.setdefault("http", piece)
    candidate = entries.get("https") or entries.get("http") or next(iter(entries.values()), "")
    if not candidate:
        return None
    if "://" not in candidate:
        candidate = f"http://{candidate}"
    return candidate.rstrip("/")


def _windows_system_proxy() -> str | None:
    """读注册表里的系统代理（ProxyEnable / ProxyServer），失败/未启用返回 None。"""
    if os.name != "nt":
        return None
    try:
        import importlib

        winreg: Any = importlib.import_module("winreg")
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not enabled:
                return None
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
    except Exception:
        return None
    return _parse_windows_proxy(server) if isinstance(server, str) else None


def codex_subprocess_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Codex 子进程环境：宿主里可能被注入的坏代理不带下去，Windows 按系统设置重建。"""
    base = os.environ if environ is None else environ
    return _sanitize_proxy_env(
        base, is_windows=(os.name == "nt"), system_proxy=_windows_system_proxy()
    )


def _format_rpc_error(error: Any) -> str:
    if isinstance(error, Mapping):
        message = error.get("message")
        code = error.get("code")
        if isinstance(message, str) and message:
            return f"{message}（code {code}）" if code is not None else message
        return json.dumps(dict(error), ensure_ascii=False)
    return str(error)


def _dig(obj: Any, *keys: str) -> Any:
    current: Any = obj
    for key in keys:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


# —— 常驻连接 ——


class CodexAppServer:
    """一份 `codex app-server` 子进程 + JSON-RPC 客户端。"""

    def __init__(
        self,
        executable: str,
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
    ) -> None:
        self.executable = executable
        self.env = dict(env) if env is not None else codex_subprocess_env()
        self.cwd = cwd
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_chunks: list[str] = []
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._queues: dict[str, asyncio.Queue[dict[str, Any] | None]] = {}
        self._server_handlers: dict[str, ServerRequestHandler] = {}
        self._server_tasks: set[asyncio.Task[Any]] = set()
        self._next_id = 0
        self._write_lock = asyncio.Lock()
        self._closed = False
        self._dead_reason: str | None = None

    # —— 状态 ——

    @property
    def process_id(self) -> int | None:
        return self._process.pid if self._process is not None and self.alive() else None

    def alive(self) -> bool:
        process = self._process
        return (
            not self._closed
            and self._dead_reason is None
            and process is not None
            and process.returncode is None
        )

    @property
    def dead_reason(self) -> str:
        return self._dead_reason or "codex app-server 已退出"

    def stderr_tail(self) -> str:
        text = "".join(self._stderr_chunks).strip()
        return text[-_STDERR_TAIL_CHARS:] if text else ""

    # —— 生命周期 ——

    async def start(self, *, timeout_s: float = _HANDSHAKE_TIMEOUT) -> None:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            self._process = await asyncio.create_subprocess_exec(
                self.executable,
                "app-server",
                cwd=self.cwd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self.env,
                creationflags=creationflags,
                limit=_READ_LIMIT,
            )
        except (OSError, ValueError) as exc:
            raise CodexAppServerError(f"启动 codex app-server 失败：{exc}") from exc
        self._reader = asyncio.create_task(self._read_loop())
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        try:
            await self.request(
                "initialize",
                {
                    "clientInfo": dict(_CLIENT_INFO),
                    "capabilities": {"experimentalApi": True},
                },
                timeout_s=timeout_s,
            )
            await self._send({"method": "initialized"})
        except Exception:
            await self.close()
            raise

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        process = self._process
        self._process = None
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                process.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(process.wait(), timeout=_EXIT_WAIT_SECONDS)
        tasks = [
            *(task for task in (self._reader, self._stderr_task) if task is not None),
            *list(self._server_tasks),
        ]
        self._server_tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._fail_pending(CodexAppServerError("codex app-server 已关闭"))

    # —— 通道 ——

    async def _send(self, payload: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None or process.returncode is not None:
            raise CodexAppServerError(self.dead_reason)
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                process.stdin.write(data)
                await process.stdin.drain()
            except (OSError, ConnectionError, RuntimeError) as exc:
                raise CodexAppServerError(f"codex app-server 管道已断开：{exc}") from exc

    async def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout_s: float = _REQUEST_TIMEOUT,
    ) -> Any:
        if not self.alive():
            raise CodexAppServerError(self.dead_reason)
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send({"id": request_id, "method": method, "params": dict(params or {})})
            return await asyncio.wait_for(future, timeout_s)
        except TimeoutError as exc:
            raise CodexAppServerError(f"codex app-server 请求超时：{method}") from exc
        finally:
            self._pending.pop(request_id, None)

    async def _drain_stderr(self) -> None:
        process = self._process
        stream = process.stderr if process is not None else None
        if stream is None:
            return
        try:
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    break
                self._stderr_chunks.append(chunk.decode("utf-8", errors="replace"))
                if len(self._stderr_chunks) > 32:
                    del self._stderr_chunks[: len(self._stderr_chunks) - 32]
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - 仅记录尾部错误，读失败不影响主流程
            return

    async def _read_loop(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        reason = "codex app-server 已退出"
        try:
            while True:
                raw = await process.stdout.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    parsed = json.loads(text)
                except ValueError:
                    _LOGGER.debug("codex app-server 非 JSON 输出：%s", text[:200])
                    continue
                if isinstance(parsed, dict):
                    await self._dispatch(parsed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - 读取层异常兜底
            reason = f"codex app-server 输出读取失败：{exc}"
        if not self._closed:
            self._dead_reason = reason
            self._fail_pending(CodexAppServerError(reason))

    async def _dispatch(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        msg_id = msg.get("id")
        if not isinstance(method, str) or not method:
            # 响应帧：{"id": <我们的请求 id>, "result" | "error": ...}
            if isinstance(msg_id, int):
                future = self._pending.get(msg_id)
                if future is not None and not future.done():
                    error = msg.get("error")
                    if error is not None:
                        future.set_exception(CodexAppServerError(_format_rpc_error(error)))
                    else:
                        future.set_result(msg.get("result"))
            return
        if msg_id is not None:
            handler, thread_id = self._server_handler_for(method, msg)
            if handler is not None:
                # 审批可能等用户很久：放进独立任务，不阻塞读循环（否则回合通知也收不到）。
                task = asyncio.create_task(
                    self._handle_approval_request(method, msg_id, msg, handler, thread_id)
                )
                self._server_tasks.add(task)
                task.add_done_callback(self._server_tasks.discard)
                return
            await self._reject_server_request(method, msg_id, msg)
            return
        params = msg.get("params")
        thread_id = params.get("threadId") if isinstance(params, Mapping) else None
        self._enqueue(thread_id if isinstance(thread_id, str) else None, msg)

    def _server_handler_for(
        self, method: str, msg: dict[str, Any]
    ) -> tuple[ServerRequestHandler | None, str | None]:
        """取该服务端请求应走的审批处理器；非审批类请求即使注册了也不接管。"""
        if not _is_approval_request(method):
            return None, None
        params = msg.get("params")
        thread_id = params.get("threadId") if isinstance(params, Mapping) else None
        if not isinstance(thread_id, str):
            thread_id = None
        handler = self._server_handlers.get(thread_id) if thread_id is not None else None
        if handler is None and len(self._server_handlers) == 1:
            # 单线程场景（或服务端未回传 threadId）只有唯一处理器可归属。
            handler = next(iter(self._server_handlers.values()))
        return handler, thread_id

    async def _handle_approval_request(
        self,
        method: str,
        msg_id: Any,
        msg: dict[str, Any],
        handler: ServerRequestHandler,
        thread_id: str | None,
    ) -> None:
        """把审批请求交给注册的处理器（通常是 UnifiedApprovalBroker），回写决定。"""
        params = msg.get("params")
        params_map = dict(params) if isinstance(params, Mapping) else {}
        try:
            approved = bool(await handler(method, params_map))
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("codex app-server 审批请求处理失败：%s", method)
            approved = False
        reply: dict[str, Any] = {
            "id": msg_id,
            "result": {"decision": "accept" if approved else "decline"},
        }
        _LOGGER.info("codex app-server 请求 %s 的审批结果：%s", method, reply["result"])
        with contextlib.suppress(CodexAppServerError):
            await self._send(reply)
        if thread_id is not None or self._queues:
            self._enqueue(
                thread_id,
                {
                    "method": SERVER_REQUEST_DECISION,
                    "params": {
                        "request": method,
                        "approved": approved,
                        "threadId": thread_id,
                    },
                },
            )

    async def _reject_server_request(self, method: str, msg_id: Any, msg: dict[str, Any]) -> None:
        _LOGGER.warning("codex app-server 发来请求 %s：UA 不自动批准，已拒绝", method)
        with contextlib.suppress(CodexAppServerError):
            await self._send(
                {
                    "id": msg_id,
                    "error": {
                        "code": -32000,
                        "message": "universal-agent 不会自动批准外部智能体的请求",
                    },
                }
            )
        params = msg.get("params")
        thread_id = params.get("threadId") if isinstance(params, Mapping) else None
        notice_tid = thread_id if isinstance(thread_id, str) else None
        if notice_tid is not None or self._queues:
            self._enqueue(
                notice_tid,
                {
                    "method": SERVER_REQUEST_DENIED,
                    "params": {"request": method, "threadId": notice_tid},
                },
            )

    def _enqueue(self, thread_id: str | None, msg: dict[str, Any]) -> None:
        queue = self._queues.get(thread_id) if thread_id is not None else None
        if queue is None and len(self._queues) == 1:
            queue = next(iter(self._queues.values()))
        if queue is not None:
            queue.put_nowait(msg)

    def _fail_pending(self, exc: CodexAppServerError) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(exc)
        for queue in list(self._queues.values()):
            with contextlib.suppress(Exception):
                queue.put_nowait(None)

    # —— 回合队列 ——

    def register_thread(
        self,
        thread_id: str,
        *,
        on_server_request: ServerRequestHandler | None = None,
    ) -> asyncio.Queue[dict[str, Any] | None]:
        if thread_id in self._queues:
            raise CodexAppServerError(f"线程 {thread_id} 已有进行中的回合")
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._queues[thread_id] = queue
        if on_server_request is not None:
            self._server_handlers[thread_id] = on_server_request
        return queue

    def unregister_thread(
        self, thread_id: str, queue: asyncio.Queue[dict[str, Any] | None]
    ) -> None:
        if self._queues.get(thread_id) is queue:
            self._queues.pop(thread_id, None)
            self._server_handlers.pop(thread_id, None)

    # —— 业务请求 ——

    async def thread_start(
        self,
        *,
        cwd: str | None = None,
        sandbox: Mapping[str, Any] | None = None,
        approval_policy: str = "never",
    ) -> str:
        params: dict[str, Any] = {"approvalPolicy": approval_policy, "threadSource": "user"}
        if cwd:
            params["cwd"] = cwd
        if sandbox is not None:
            params["sandboxPolicy"] = dict(sandbox)
        result = await self.request("thread/start", params)
        thread_id = _dig(result, "thread", "id")
        if not isinstance(thread_id, str) or not thread_id:
            raise CodexAppServerError("thread/start 未返回线程 id")
        return thread_id

    async def thread_resume(
        self,
        thread_id: str,
        *,
        cwd: str | None = None,
        sandbox: Mapping[str, Any] | None = None,
        approval_policy: str = "never",
    ) -> str:
        params: dict[str, Any] = {
            "threadId": thread_id,
            "excludeTurns": True,
            "approvalPolicy": approval_policy,
        }
        if cwd:
            params["cwd"] = cwd
        if sandbox is not None:
            params["sandboxPolicy"] = dict(sandbox)
        result = await self.request("thread/resume", params)
        resumed = _dig(result, "thread", "id")
        return resumed if isinstance(resumed, str) and resumed else thread_id

    async def turn_start(
        self,
        thread_id: str,
        prompt: str,
        *,
        sandbox: Mapping[str, Any] | None = None,
        approval_policy: str | None = None,
        model: str | None = None,
    ) -> str:
        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt}],
        }
        if sandbox is not None:
            params["sandboxPolicy"] = dict(sandbox)
        if approval_policy is not None:
            params["approvalPolicy"] = approval_policy
        if model:
            params["model"] = model
        result = await self.request("turn/start", params)
        turn_id = _dig(result, "turn", "id")
        if not isinstance(turn_id, str) or not turn_id:
            raise CodexAppServerError("turn/start 未返回回合 id")
        return turn_id

    async def interrupt(self, thread_id: str, turn_id: str) -> None:
        with contextlib.suppress(CodexAppServerError):
            await self.request(
                "turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout_s=10.0
            )


# —— 进程内共享表 ——


class CodexAppServerPool:
    """按 (可执行文件, 代理) 复用的常驻 app-server 表；退出/崩溃后下次自动重建。"""

    def __init__(self) -> None:
        self._servers: dict[tuple[str, str, str, str], CodexAppServer] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _executable_key(executable: str) -> str:
        if os.path.sep in executable or (os.path.altsep and os.path.altsep in executable):
            return os.path.normcase(os.path.abspath(executable))
        return executable

    async def acquire(
        self,
        executable: str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CodexAppServer:
        clean_env = dict(env) if env is not None else codex_subprocess_env()
        key = (
            self._executable_key(executable),
            clean_env.get("HTTP_PROXY", ""),
            clean_env.get("HTTPS_PROXY", ""),
            clean_env.get("UA_DATA_DIR", ""),
        )
        async with self._lock:
            server = self._servers.get(key)
            if server is not None and server.alive():
                return server
            if server is not None:
                with contextlib.suppress(Exception):
                    await server.close()
                self._servers.pop(key, None)
            fresh = CodexAppServer(executable, env=clean_env, cwd=cwd)
            await fresh.start()
            self._servers[key] = fresh
            return fresh

    def process_ids(self) -> list[int]:
        return [pid for server in self._servers.values() if (pid := server.process_id) is not None]

    async def close(self) -> None:
        servers = list(self._servers.values())
        self._servers.clear()
        for server in servers:
            with contextlib.suppress(Exception):
                await server.close()

    def __len__(self) -> int:
        return len(self._servers)


_POOLS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, CodexAppServerPool] = (
    weakref.WeakKeyDictionary()
)


def get_codex_pool() -> CodexAppServerPool:
    """取当前事件循环的共享表（测试里每个 TestClient 循环各自一份，互不串进程）。"""
    loop = asyncio.get_running_loop()
    pool = _POOLS.get(loop)
    if pool is None:
        pool = CodexAppServerPool()
        _POOLS[loop] = pool
    return pool


async def close_codex_pool() -> None:
    """关掉当前事件循环的共享表（应用 lifespan 收尾调用）。"""
    pool = _POOLS.pop(asyncio.get_running_loop(), None)
    if pool is not None:
        await pool.close()


__all__ = [
    "SERVER_REQUEST_DECISION",
    "SERVER_REQUEST_DENIED",
    "CodexAppServer",
    "CodexAppServerError",
    "CodexAppServerPool",
    "ServerRequestHandler",
    "close_codex_pool",
    "codex_subprocess_env",
    "get_codex_pool",
]
