"""本地执行环境：工作区越界防护、可取消的子进程、有上限的输出。

三个必须做对的地方：

1. **路径监狱。** 所有路径先 `resolve()` 再判 `is_relative_to(root)`。只做字符串前缀判断会被
   `../` 和符号链接绕过——这是最经典的沙箱逃逸。
2. **子进程树。** 只 kill 直接子进程，`sh -c "npm test"` 的孙进程会变成孤儿继续跑，
   于是"取消"看起来生效了但机器仍在满载。必须按进程组杀。
3. **输出上限。** 一个 `cat` 大文件就能把整个上下文窗口吃掉。截断时明确写出被截掉多少字节，
   而不是静默切掉——模型需要知道它看到的是不完整的。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from universal_agent.execution.base import ExecResult
from universal_agent.kernel.cancel import Cancelled, CancelToken
from universal_agent.kernel.errors import AgentError, ErrorCode


class ExecError(AgentError):
    code = ErrorCode.EXEC_FAILED


def truncate_middle(text: str, limit: int) -> tuple[str, bool]:
    """保留头尾、切掉中间：报错信息通常在尾部，进度信息通常在中部。"""
    if len(text) <= limit:
        return text, False
    head = limit // 2
    tail = limit - head
    omitted = len(text) - limit
    return f"{text[:head]}\n…[{omitted} chars omitted]…\n{text[-tail:]}", True


class Workspace:
    """一个根目录 + 越界检查。所有文件类工具都必须经过它，不允许自己拼 path。"""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).expanduser().resolve()
        if not self._root.exists():
            raise ExecError(f"workspace root does not exist: {self._root}")

    @property
    def root(self) -> Path:
        return self._root

    def resolve(self, path: str) -> Path:
        raw = Path(path).expanduser()
        candidate = raw if raw.is_absolute() else self._root / raw
        # strict=False：允许写一个尚不存在的文件；越界判断只依赖规范化后的路径。
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self._root):
            raise ExecError(
                f"path escapes workspace: {path}",
                code=ErrorCode.EXEC_PATH_ESCAPE,
                details={"root": str(self._root), "requested": path},
            )
        return resolved

    def display(self, path: Path) -> str:
        """统一用 `/` 分隔。

        Windows 的 `\\` 会原样进模型上下文，模型再拼回路径时就多一次转义；
        跨平台一致比"符合本地习惯"重要。
        """
        try:
            return path.relative_to(self._root).as_posix() or "."
        except ValueError:  # pragma: no cover - resolve() 已保证在根内
            return path.as_posix()


class LocalExecution:
    def __init__(self, workspace: Workspace, *, max_output_chars: int = 30_000) -> None:
        self._workspace = workspace
        self._max_output = max_output_chars

    @property
    def workspace(self) -> Workspace:
        return self._workspace

    # —— 文件 ——

    async def read_text(self, path: str, *, limit: int = 200_000) -> tuple[str, bool]:
        target = self._workspace.resolve(path)
        if not target.exists():
            raise ExecError(f"file not found: {path}", details={"path": path})
        if target.is_dir():
            raise ExecError(f"is a directory: {path}", details={"path": path})
        raw = await asyncio.to_thread(target.read_bytes)
        text = raw.decode("utf-8", errors="replace")
        text, truncated = truncate_middle(text, limit)
        return text, truncated or len(raw) > len(text.encode("utf-8", errors="replace"))

    async def write_text(self, path: str, text: str) -> int:
        target = self._workspace.resolve(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = text.encode("utf-8")
        await asyncio.to_thread(target.write_bytes, data)
        return len(data)

    async def list_dir(self, path: str) -> list[str]:
        target = self._workspace.resolve(path or ".")
        if not target.is_dir():
            raise ExecError(f"not a directory: {path}", details={"path": path})
        entries = await asyncio.to_thread(lambda: sorted(target.iterdir(), key=lambda p: p.name))
        out: list[str] = []
        for entry in entries:
            suffix = "/" if entry.is_dir() else ""
            out.append(f"{self._workspace.display(entry)}{suffix}")
        return out

    async def glob(self, pattern: str, *, limit: int = 500) -> list[str]:
        # 用工作区做基准而不是进程 cwd：Agent 看到的路径必须与它读到的目录一致。
        matches = await asyncio.to_thread(lambda: sorted(self._workspace.root.glob(pattern)))
        return [self._workspace.display(p) for p in matches[:limit]]

    # —— 进程 ——

    async def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout_s: float | None = None,
        cancel: CancelToken | None = None,
    ) -> ExecResult:
        workdir = self._workspace.resolve(cwd) if cwd else self._workspace.root
        started = asyncio.get_running_loop().time()
        if cancel is not None:
            cancel.raise_if_cancelled()

        proc = await _spawn(command, workdir)
        communicate = asyncio.ensure_future(proc.communicate())
        waiters: set[asyncio.Future[Any]] = {communicate}
        cancel_wait: asyncio.Future[None] | None = None
        if cancel is not None:
            cancel_wait = asyncio.ensure_future(cancel.wait())
            waiters.add(cancel_wait)
        try:
            done, _ = await asyncio.wait(waiters, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED)
            timed_out = not done
            if cancel_wait is not None and cancel_wait in done:
                await _terminate(proc)
                await _drain(communicate)
                if cancel is None:  # pragma: no cover - 只有传了 token 才会走到这里
                    raise ExecError("process cancelled without token")
                raise Cancelled(cancel)
            if timed_out:
                await _terminate(proc)
                stdout_b, stderr_b = await _drain(communicate)
                return self._result(stdout_b, stderr_b, -1, started, timed_out=True)
            stdout_b, stderr_b = communicate.result()
            return self._result(stdout_b, stderr_b, proc.returncode or 0, started, timed_out=False)
        finally:
            if cancel_wait is not None and not cancel_wait.done():
                cancel_wait.cancel()
            if not communicate.done():  # pragma: no cover - 只在异常路径命中
                communicate.cancel()

    def _result(
        self,
        stdout_b: bytes,
        stderr_b: bytes,
        exit_code: int,
        started: float,
        *,
        timed_out: bool,
    ) -> ExecResult:
        loop = asyncio.get_running_loop()
        stdout, t1 = truncate_middle(
            stdout_b.decode("utf-8", errors="replace"), self._max_output
        )
        stderr, t2 = truncate_middle(
            stderr_b.decode("utf-8", errors="replace"), self._max_output // 2
        )
        return ExecResult(
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            timed_out=timed_out,
            duration_ms=int((loop.time() - started) * 1000),
            truncated=t1 or t2,
        )


async def _spawn(command: str, workdir: Path) -> asyncio.subprocess.Process:
    """两个平台的开场参数不同，所以只能分支，不能拼 dict 再展开（类型会塌成 object）。"""
    if os.name == "nt":
        # CREATE_NEW_PROCESS_GROUP：取消时能整组杀掉，而不是留下孙进程。
        return await asyncio.create_subprocess_shell(
            command,
            cwd=str(workdir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=0x00000200,
        )
    return await asyncio.create_subprocess_shell(
        command,
        cwd=str(workdir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    if os.name == "nt":
        # Windows 没有进程组信号；taskkill /T 是唯一可靠的整树终止方式。
        killer = await asyncio.create_subprocess_exec(
            "taskkill", "/F", "/T", "/PID", str(proc.pid),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await killer.wait()
    else:
        killpg = getattr(os, "killpg", None)
        getpgid = getattr(os, "getpgid", None)
        if killpg is None or getpgid is None:  # pragma: no cover - 非 POSIX
            proc.kill()
        else:
            try:
                killpg(getpgid(proc.pid), 9)
            except (ProcessLookupError, PermissionError):  # pragma: no cover - 进程已退出
                proc.kill()
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except TimeoutError:  # pragma: no cover - 极端情况
        proc.kill()




async def _drain(task: asyncio.Future[tuple[bytes, bytes]]) -> tuple[bytes, bytes]:
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=5)
    except (TimeoutError, asyncio.CancelledError):  # pragma: no cover - 孙进程仍持有管道
        return b"", b""


__all__ = ["ExecError", "LocalExecution", "Workspace", "truncate_middle"]
