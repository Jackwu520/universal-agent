"""网页内嵌终端路由：`WS /terminal/stream`。

在浏览器右侧检视面板里直接开一个本地交互式 shell（xterm.js ↔ PTY），让用户
自己敲终端命令。这是用户在界面上的终端入口，**不经过 Agent loop、不注册为工具、
不落盘**；只做鉴权、协议帧转换与 PTY 桥接。

协议契约（前后端共同遵守）：

- `WS /terminal/stream?cols=<n>&rows=<n>`：鉴权与 `/voice/stream` 同一管理凭据
  （cookie `ua_admin` / query `token=` / header `x-ua-control-token`），并且要求
  回环地址；未授权在 accept 之前 `close(4403)`（真实 uvicorn 下表现为握手 403）。
- 依赖：Windows 的 ConPTY 由可选依赖 `pywinpty` 提供，POSIX 用标准库 `pty`；
  缺依赖时发 `{"type":"error","code":"UNAVAILABLE",...}` 后 `close(1011)`。
- 服务端 → 客户端：先发 `{"type":"ready","shell":..,"cwd":..,"cols":..,"rows":..}`；
  随后 PTY 输出一律走 **binary 帧**；shell 退出时发 `{"type":"exit"}` 并正常关闭；
  坏帧回 `error`（`BAD_INPUT`）；并发会话超过 `MAX_ACTIVE_SESSIONS` 回
  `TOO_MANY_SESSIONS`。
- 客户端 → 服务端（text JSON）：`{"type":"input","data":str}`、
  `{"type":"resize","cols":n,"rows":n}`；单帧输入上限 `MAX_INPUT_CHARS`。
- 终端 cwd 固定为**当前工作区根目录**，不接受客户端指定；断开连接即终止子进程。
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import importlib
import json
import logging
import os
import shutil
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from universal_agent.interfaces.api.product_support import ApiDeps, is_loopback_host

# 未授权时在 accept 前以该码关闭；真实 uvicorn 下表现为握手 HTTP 403。
WS_BAD_AUTH_CODE = 4403
# 单帧输入上限（字符）：粘贴一大段命令足够用，又不至于把 JSON 帧撑爆。
MAX_INPUT_CHARS = 65_536
# 同一后端同时打开的终端会话上限：防误开/循环重连把进程数打满。
MAX_ACTIVE_SESSIONS = 4
DEFAULT_COLS = 80
DEFAULT_ROWS = 24
MIN_COLS, MAX_COLS = 20, 400
MIN_ROWS, MAX_ROWS = 5, 200
READ_CHUNK = 65_536

logger = logging.getLogger(__name__)

# 用模块级常量而不是在函数里写 `sys.platform == "win32"`：mypy 会按当前平台收窄
# `sys.platform`，在 Windows 上跑检查时把 POSIX 分支判成不可达，在 Linux 上又把
# Windows 分支判成不可达。运行期布尔没有这个问题。
IS_WINDOWS = os.name == "nt"

_ACTIVE_LOCK = threading.Lock()
_active_sessions = 0


class TerminalSession(Protocol):
    """一个 PTY 会话的最小契约（真实实现与测试桩共用）。"""

    shell: str

    def read(self) -> bytes:
        """阻塞读一段 PTY 输出；shell 退出/通道关闭时返回 `b""`。"""

    def write(self, data: str) -> None: ...

    def resize(self, cols: int, rows: int) -> None: ...

    def close(self) -> None: ...


def _acquire_slot() -> bool:
    global _active_sessions
    with _ACTIVE_LOCK:
        if _active_sessions >= MAX_ACTIVE_SESSIONS:
            return False
        _active_sessions += 1
        return True


def _release_slot() -> None:
    global _active_sessions
    with _ACTIVE_LOCK:
        _active_sessions = max(0, _active_sessions - 1)


def active_terminal_sessions() -> int:
    """当前进程内活跃的终端会话数（观测/测试用）。"""
    with _ACTIVE_LOCK:
        return _active_sessions


def _presented_ws_token(websocket: WebSocket) -> str:
    """WS 凭据三个来源：query `token=`、header `x-ua-control-token`、admin cookie。"""
    for candidate in (
        websocket.query_params.get("token"),
        websocket.headers.get("x-ua-control-token"),
        websocket.cookies.get("ua_admin"),
    ):
        if candidate:
            return str(candidate)
    return ""


def _ws_authorized(websocket: WebSocket, state: Any) -> bool:
    """与 `_require_admin` 同一管理凭据的常量时间比较；空凭据一律拒绝。"""
    expected = str(getattr(state, "admin_token", "") or "")
    presented = _presented_ws_token(websocket)
    if not expected or not presented:
        return False
    return hmac.compare_digest(presented, expected)


def _clamp_int(raw: Any, default: int, low: int, high: int) -> int:
    try:
        value = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _default_shell() -> str:
    """默认 shell：Windows 优先 pwsh / powershell（交互体验好于 cmd），POSIX 用 $SHELL。"""
    if IS_WINDOWS:
        for candidate in ("pwsh", "powershell"):
            found = shutil.which(candidate)
            if found:
                return found
        return os.environ.get("COMSPEC") or shutil.which("cmd.exe") or "cmd.exe"
    for shell_path in (os.environ.get("SHELL"), "/bin/bash", "/bin/sh"):
        if shell_path and Path(shell_path).is_file():
            return shell_path
    return "/bin/sh"


def _terminal_env() -> dict[str, str]:
    """交互式终端环境：用户的本地 shell 应当就是它平常的样子，只补终端色彩变量。"""
    env = dict(os.environ)
    env["TERM"] = "xterm-256color"
    env["COLORTERM"] = "truecolor"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


class _WinPtySession:
    """Windows：pywinpty 驱动的 ConPTY（回退 winpty）伪终端。"""

    def __init__(self, cwd: Path, cols: int, rows: int, env: dict[str, str]) -> None:
        try:
            import winpty
        except ImportError as exc:  # pragma: no cover - Windows 缺可选依赖时才会走到
            raise ImportError('缺少终端依赖 pywinpty：请执行 pip install -e ".[terminal]"') from exc
        self.shell = _default_shell()
        self._proc: Any = winpty.PtyProcess.spawn(
            [self.shell], cwd=str(cwd), env=env, dimensions=(rows, cols)
        )

    def read(self) -> bytes:
        try:
            text = self._proc.read(READ_CHUNK)
        except EOFError:
            return b""
        except Exception:
            return b""
        if not text:
            return b""
        return str(text).encode("utf-8", "replace")

    def write(self, data: str) -> None:
        with contextlib.suppress(Exception):
            self._proc.write(data)

    def resize(self, cols: int, rows: int) -> None:
        with contextlib.suppress(Exception):
            self._proc.setwinsize(rows, cols)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._proc.terminate(force=True)
        with contextlib.suppress(Exception):
            self._proc.close(force=True)


def _posix_module(name: str) -> Any:
    """按需加载 POSIX 专有标准库模块：Windows 上不存在，也避开 mypy 的平台收窄
    （在 Windows 上检查时不认 `fcntl.ioctl` / `signal.SIGHUP` 等属性）。"""
    return importlib.import_module(name)


class _PosixPtySession:
    """POSIX：标准库 `pty` 起一个独立会话组的交互式 shell。"""

    def __init__(self, cwd: Path, cols: int, rows: int, env: dict[str, str]) -> None:
        fcntl = _posix_module("fcntl")
        pty = _posix_module("pty")
        struct = _posix_module("struct")
        subprocess = _posix_module("subprocess")
        termios = _posix_module("termios")

        self.shell = _default_shell()
        master_fd, slave_fd = pty.openpty()
        with contextlib.suppress(OSError):
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        try:
            self._proc = subprocess.Popen(
                [self.shell],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                cwd=str(cwd),
                env=env,
                start_new_session=True,
                close_fds=True,
            )
        except Exception:
            os.close(master_fd)
            os.close(slave_fd)
            raise
        os.close(slave_fd)
        self._fd = master_fd
        self._closed = False

    def read(self) -> bytes:
        try:
            data = os.read(self._fd, READ_CHUNK)
        except OSError:
            return b""
        return data

    def write(self, data: str) -> None:
        with contextlib.suppress(OSError):
            os.write(self._fd, data.encode("utf-8", "replace"))

    def resize(self, cols: int, rows: int) -> None:
        fcntl = _posix_module("fcntl")
        struct = _posix_module("struct")
        termios = _posix_module("termios")

        with contextlib.suppress(OSError, ValueError):
            fcntl.ioctl(self._fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def close(self) -> None:
        # os.killpg / os.getpgid 在 Windows 的 os 模块上不存在，按 POSIX 模块取。
        posix_os = _posix_module("os")
        signal = _posix_module("signal")

        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            posix_os.killpg(posix_os.getpgid(self._proc.pid), signal.SIGHUP)
        with contextlib.suppress(Exception):
            self._proc.wait(timeout=1.0)
        if self._proc.poll() is None:
            with contextlib.suppress(Exception):
                posix_os.killpg(posix_os.getpgid(self._proc.pid), signal.SIGKILL)
        with contextlib.suppress(OSError):
            os.close(self._fd)


def _open_terminal_session(cwd: Path, cols: int, rows: int, env: dict[str, str]) -> TerminalSession:
    if IS_WINDOWS:
        return _WinPtySession(cwd, cols, rows, env)
    return _PosixPtySession(cwd, cols, rows, env)


def _workspace_root(deps: ApiDeps) -> Path | None:
    """当前工作区根目录：终端只允许落在这里。"""
    try:
        runtime = deps.get_runtime()
    except Exception:
        return None
    execution = getattr(runtime, "execution", None)
    workspace = getattr(execution, "workspace", None)
    root = getattr(workspace, "root", None)
    if root is None:
        root = getattr(getattr(runtime, "settings", None), "workspace", None)
    if root is None:
        return None
    try:
        resolved = Path(root).expanduser().resolve()
    except OSError:
        return None
    return resolved if resolved.is_dir() else None


def _safe_close(session: TerminalSession) -> None:
    with contextlib.suppress(Exception):
        session.close()


async def _send_error(websocket: WebSocket, code: str, message: str) -> None:
    with contextlib.suppress(Exception):
        await websocket.send_json({"type": "error", "code": code, "message": message})


async def _pump_output(websocket: WebSocket, session: TerminalSession) -> None:
    """PTY 输出 → WS binary 帧；读到 EOF 说明 shell 退出了。"""
    while True:
        chunk = await asyncio.to_thread(session.read)
        if not chunk:
            break
        await websocket.send_bytes(chunk)
    with contextlib.suppress(Exception):
        await websocket.send_json({"type": "exit"})
    with contextlib.suppress(Exception):
        await websocket.close(code=1000)


async def _pump_input(websocket: WebSocket, session: TerminalSession) -> None:
    """WS 文本帧 → PTY 写入 / 窗口尺寸调整。"""
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return
        raw = message.get("text")
        if raw is None:
            if message.get("bytes") is not None:
                await _send_error(websocket, "BAD_INPUT", "终端输入只接受文本 JSON 帧")
            continue
        if len(raw) > MAX_INPUT_CHARS:
            await _send_error(websocket, "BAD_INPUT", "终端消息过长")
            continue
        try:
            command = json.loads(raw)
        except ValueError:
            await _send_error(websocket, "BAD_INPUT", "终端消息不是合法 JSON")
            continue
        if not isinstance(command, dict):
            await _send_error(websocket, "BAD_INPUT", "终端消息必须是 JSON 对象")
            continue
        kind = command.get("type")
        if kind == "input":
            data = command.get("data")
            if not isinstance(data, str):
                await _send_error(websocket, "BAD_INPUT", "input 帧缺少 data 字符串")
                continue
            if len(data) > MAX_INPUT_CHARS:
                await _send_error(websocket, "BAD_INPUT", "单次输入过长")
                continue
            await asyncio.to_thread(session.write, data)
        elif kind == "resize":
            cols = _clamp_int(command.get("cols"), DEFAULT_COLS, MIN_COLS, MAX_COLS)
            rows = _clamp_int(command.get("rows"), DEFAULT_ROWS, MIN_ROWS, MAX_ROWS)
            await asyncio.to_thread(session.resize, cols, rows)
        else:
            await _send_error(websocket, "BAD_INPUT", f"未知帧类型：{kind!r}")


def register_terminal_routes(
    api: Any,
    deps: ApiDeps,
    admin_dependencies: list[Any],
    *,
    open_session: Callable[[Path, int, int, dict[str, str]], TerminalSession] | None = None,
) -> None:
    """把终端 WebSocket 路由挂到 FastAPI 应用。

    `admin_dependencies` 与语音路由同形参（WS 在 FastAPI 里不套 Depends，鉴权在
    处理函数内按同样凭据手工校验）；`open_session` 只给测试注入桩会话用。
    """
    router = APIRouter()

    @router.websocket("/terminal/stream")
    async def terminal_stream(websocket: WebSocket) -> None:
        state = deps.state
        if state is None or not _ws_authorized(websocket, state):
            await websocket.close(code=WS_BAD_AUTH_CODE)
            return
        client = websocket.client
        if not is_loopback_host(client.host if client is not None else ""):
            await websocket.close(code=WS_BAD_AUTH_CODE)
            return
        await websocket.accept()

        cols = _clamp_int(websocket.query_params.get("cols"), DEFAULT_COLS, MIN_COLS, MAX_COLS)
        rows = _clamp_int(websocket.query_params.get("rows"), DEFAULT_ROWS, MIN_ROWS, MAX_ROWS)
        root = _workspace_root(deps)
        if root is None:
            await _send_error(websocket, "UNAVAILABLE", "当前工作区不可用，无法打开终端")
            await websocket.close(code=1011)
            return
        if not _acquire_slot():
            await _send_error(
                websocket,
                "TOO_MANY_SESSIONS",
                "打开的终端会话过多，请先关闭其他终端",
            )
            await websocket.close(code=1011)
            return

        session: TerminalSession | None = None
        session_closed = False
        factory = open_session or _open_terminal_session
        try:
            try:
                session = await asyncio.to_thread(factory, root, cols, rows, _terminal_env())
            except ImportError as exc:
                await _send_error(websocket, "UNAVAILABLE", str(exc))
                await websocket.close(code=1011)
                return
            except Exception as exc:
                logger.warning("terminal spawn failed: %s", exc)
                await _send_error(websocket, "UNAVAILABLE", f"终端启动失败：{exc}")
                await websocket.close(code=1011)
                return

            await websocket.send_json(
                {
                    "type": "ready",
                    "shell": session.shell,
                    "cwd": str(root),
                    "cols": cols,
                    "rows": rows,
                }
            )
            output = asyncio.create_task(_pump_output(websocket, session))
            incoming = asyncio.create_task(_pump_input(websocket, session))
            try:
                done, pending = await asyncio.wait(
                    {output, incoming}, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                # 先关 PTY（让阻塞在 read 上的线程立刻返回），再等两边收尾。
                await asyncio.to_thread(_safe_close, session)
                session_closed = True
                # 逐个收割已取消的子任务：不用 gather（对已取消子任务组 gather，外层再被
                # 取消时 _GatheringFuture.cancel 返回 False，会触发二次取消并抛出无消息
                # 的 CancelledError，anyio 识别不了导致 TestClient 退出时偶发崩溃）。
                for task in pending:
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await task
                for task in done:
                    with contextlib.suppress(Exception):
                        task.result()
            finally:
                # 只发出取消、不在 finally 里 await：外层任务被取消（TestClient 退出 /
                # 服务端关停）时若在这里吞掉 CancelledError，取消就传不出去。
                for task in (output, incoming):
                    task.cancel()
        except WebSocketDisconnect:
            pass
        finally:
            # finally 里不做 await：即便处理协程被取消（TestClient 退出/服务端关停），
            # 关闭子进程与归还并发槽位也一定发生。
            if session is not None and not session_closed:
                threading.Thread(
                    target=_safe_close,
                    args=(session,),
                    name="ua-terminal-close",
                    daemon=True,
                ).start()
            _release_slot()

    api.include_router(router)


__all__ = [
    "MAX_ACTIVE_SESSIONS",
    "MAX_INPUT_CHARS",
    "WS_BAD_AUTH_CODE",
    "TerminalSession",
    "active_terminal_sessions",
    "register_terminal_routes",
]
