"""本地执行环境：工作区越界防护、可取消的子进程、有上限的输出。

三个必须做对的地方：

1. **路径监狱。** 所有路径先 `resolve()` 再判 `is_relative_to(root)`。只做字符串前缀判断会被
   `../` 和符号链接绕过——这是最经典的沙箱逃逸。
2. **子进程树。** 只 kill 直接子进程，`sh -c "npm test"` 的孙进程会变成孤儿继续跑，
   于是"取消"看起来生效了但机器仍在满载。必须按进程组杀（实现在 `process.py`）。
3. **输出上限。** 一个 `cat` 大文件就能把整个上下文窗口吃掉。截断时明确写出被截掉多少字节，
   而不是静默切掉——模型需要知道它看到的是不完整的。

`run()` 是"启动 + 等到结束"，`start()` 是"只启动，把等待权交给调用方"。后者存在的理由见
`handles.py`：有些命令注定跑不完一个 `timeout_s`，杀掉重跑永远不会更快。
两条路径共用同一份 `process` / `output` 实现，所以口径不会漂移。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import shlex
from pathlib import Path
from typing import Unpack

from universal_agent.kernel.cancel import CancelToken
from universal_agent.kernel.errors import (
    AgentError,
    ErrorCode,
)
from universal_agent.kernel.fs import (
    CommitChecks,
    commit_atomic_write,
    discard_prepared_write,
    prepare_atomic_write,
)
from universal_agent.tool.execution.base import ExecResult
from universal_agent.tool.execution.handles import ExecHandle
from universal_agent.tool.execution.output import truncate_middle
from universal_agent.tool.execution.process import (
    spawn,
    spawn_argv,
)
from universal_agent.tool.execution.sandbox import SandboxSetupError
from universal_agent.tool.execution.sniff import (
    PROBE_BYTES,
    BinaryInfo,
    sniff_bytes,
)

# 扫描/统计类工具共同跳过的目录名：版本控制、依赖、缓存与运行数据。
# `.ua` 是运行数据（会话、记忆、落盘的大输出），不是项目内容——`grep` 扫到只会
# 返回工具自己的日志；删除影响面枚举同样跳过这些目录，避免把 `node_modules`
# 的几万个条目算进去。两个工具共用此集合，口径不会漂移。
SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        ".ua",
    }
)


class ExecError(AgentError):
    code = ErrorCode.EXEC_FAILED


class UneditableTextError(AgentError):
    """文件不能安全地作为文本读改写（二进制 / 非法 UTF-8 / 超过编辑上限）。

    编辑会写回整份文本，所以读取侧不能像展示读取那样 `errors="replace"` 容错或
    截断中间；这类文件必须明确拒绝，原文件字节保持不变（07-01）。
    """

    code = ErrorCode.TOOL_FAILED


async def atomic_write_bytes_async(
    target: Path,
    data: bytes,
    *,
    expected_sha256: str | None = None,
    expect_absent: bool = False,
    **checks: Unpack[CommitChecks],
) -> None:
    """取消安全的两阶段原子写：线程里只做"准备 tmp"，替换提交在事件循环同步完成。

    取消只可能落在准备阶段：此时目标文件尚未被触碰，等准备线程结束后删除 tmp 并
    继续抛出 `CancelledError`——不会出现"协程已取消但后台线程随后完成替换"导致
    文件已改而台账/已读记录未更新的不一致。提交阶段（版本校验 + chmod + replace）
    是同步代码，与随后的台账登记之间没有 await，取消无法插队。
    """
    prepare_task: asyncio.Task[Path] = asyncio.ensure_future(
        asyncio.to_thread(prepare_atomic_write, target, data)
    )
    try:
        tmp = await asyncio.shield(prepare_task)
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None:
            current.uncancel()
        prepared: Path | None = None
        with contextlib.suppress(BaseException):
            prepared = await asyncio.wait_for(asyncio.shield(prepare_task), timeout=10)
        if prepared is not None:
            with contextlib.suppress(BaseException):
                await asyncio.to_thread(discard_prepared_write, prepared)
        raise
    try:
        commit_atomic_write(
            tmp, target, expected_sha256=expected_sha256, expect_absent=expect_absent, **checks
        )
    except BaseException:
        with contextlib.suppress(BaseException):
            await asyncio.to_thread(discard_prepared_write, tmp)
        raise


def display_path(path: Path, root: Path, *, resolve: bool = False) -> str:
    """把路径显示为相对工作区、统一 `/` 分隔的形式。

    Windows 的 `\\` 会原样进模型上下文，模型再拼回路径时就多一次转义；
    跨平台一致比"符合本地习惯"重要。`resolve=True` 时先解析符号链接再求相对
    路径（调用方传入可能未规范化的路径）；无法求相对路径时退回原路径的 POSIX 形式。
    """
    try:
        candidate = path.resolve() if resolve else path
        return candidate.relative_to(root).as_posix() or "."
    except ValueError:  # pragma: no cover - 调用方通常已保证在根内
        return path.as_posix()


class Workspace:
    """一个根目录 + 越界检查。所有文件类工具都必须经过它，不允许自己拼 path。"""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).expanduser().resolve()
        if not self._root.exists():
            raise ExecError(f"workspace root does not exist: {self._root}")

    @property
    def root(self) -> Path:
        return self._root

    def switch(self, root: str | Path) -> Path:
        """换根，返回换之前的值（失败时调用方据此回滚）。

        原地改而不是造新实例：`LocalExecution` 与全部文件工具都持有同一个 Workspace，
        重造一个会让工具继续指向旧目录——表面上"切换成功"，实际文件还写在老地方。
        校验放在调用方（Runtime）：这里只负责改，因为"允许切到哪些目录"是产品策略，
        不是路径监狱的职责。
        """
        old = self._root
        candidate = Path(root).expanduser().resolve()
        if not candidate.is_dir():
            raise ExecError(f"workspace root is not a directory: {candidate}")
        self._root = candidate
        return old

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
        return display_path(path, self._root)


class LocalExecution:
    def __init__(self, workspace: Workspace, *, max_output_chars: int = 30_000) -> None:
        self._workspace = workspace
        self._max_output = max_output_chars

    @property
    def workspace(self) -> Workspace:
        return self._workspace

    @property
    def max_output_chars(self) -> int:
        return self._max_output

    # —— 文件 ——

    async def read_text_with_sha(self, path: str, *, limit: int = 200_000) -> tuple[str, bool, str]:
        """读取展示文本并附带同一次读取的原始字节指纹（单次读盘）。

        展示文本与观察指纹必须同源：分开读两次时，外部编辑器在两次之间保存会让模型
        看到旧内容却登记新版本指纹，随后基于旧内容的覆盖就无法被守卫拦住。
        """
        target = self._workspace.resolve(path)
        if not target.exists():
            raise ExecError(f"file not found: {path}", details={"path": path})
        if target.is_dir():
            raise ExecError(f"is a directory: {path}", details={"path": path})

        # 越界校验已过，才做类型探测：先读固定长度头部（不整读大文件），
        # 命中二进制就返回可读说明，绝不把字节替换解码成乱码喂给模型（A02）。
        def _probe() -> BinaryInfo:
            with target.open("rb") as fh:
                head = fh.read(PROBE_BYTES)
            return sniff_bytes(head, ext=target.suffix)

        info = await asyncio.to_thread(_probe)
        if info.kind != "text":
            note = info.describe(self._workspace.display(target))
            # 说明文本本身不受 limit 影响（很短）；truncated=False 表示"没有原文被截"。
            return note, False, hashlib.sha256(note.encode("utf-8")).hexdigest()

        raw = await asyncio.to_thread(target.read_bytes)
        text = raw.decode("utf-8", errors="replace")
        text, truncated = truncate_middle(text, limit)
        return (
            text,
            truncated or len(raw) > len(text.encode("utf-8", errors="replace")),
            hashlib.sha256(raw).hexdigest(),
        )

    async def read_text(self, path: str, *, limit: int = 200_000) -> tuple[str, bool]:
        text, truncated, _sha = await self.read_text_with_sha(path, limit=limit)
        return text, truncated

    async def read_text_for_edit(self, path: str, *, limit: int) -> tuple[str, bytes]:
        """严格读取用于写回的文本，返回 `(text, 原始字节)`。

        与面向展示的 `read_text`（容错解码 + 截断中间）不同：编辑会写回整份内容，
        因此这里必须保证读到的文本与原始字节可无损往返：
        - 超过 `limit` 字节直接拒绝，绝不把截断后的文本写回（07-01）；
        - 二进制签名文件与含 NUL 字节的文件拒绝；
        - 必须严格 UTF-8 解码；UTF-8 BOM 解码为 U+FEFF 并原样编码回去，CRLF
          解码为 `\\r\\n` 原样保留；非法字节拒绝而不是替换成 U+FFFD 写回。
        """
        target = self._workspace.resolve(path)
        if not target.exists():
            raise ExecError(f"file not found: {path}", details={"path": path})
        if target.is_dir():
            raise ExecError(f"is a directory: {path}", details={"path": path})
        rel = self._workspace.display(target)
        limit_title = f"{limit}-byte edit limit"

        def _read() -> bytes:
            size = target.stat().st_size
            if size > limit:
                raise UneditableTextError(
                    f"{rel} is too large to edit safely: {size} bytes exceeds the "
                    f"{limit_title}; refusing to write back truncated content",
                    details={"path": rel, "size": size, "limit": limit},
                )
            with target.open("rb") as handle:
                head = handle.read(PROBE_BYTES)
                info = sniff_bytes(head, ext=target.suffix)
                if info.kind != "text":
                    raise UneditableTextError(
                        f"{rel} is not editable text: {info.describe(rel)}",
                        details={"path": rel, "kind": info.kind},
                    )
                raw = head + handle.read(limit + 1 - len(head))
            if len(raw) > limit:
                raise UneditableTextError(
                    f"{rel} is too large to edit safely: more than {limit_title}; "
                    "refusing to write back truncated content",
                    details={"path": rel, "limit": limit},
                )
            if b"\x00" in raw:
                raise UneditableTextError(
                    f"{rel} contains NUL bytes (binary data); refusing to rewrite it as text",
                    details={"path": rel},
                )
            return raw

        raw = await asyncio.to_thread(_read)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise UneditableTextError(
                f"{rel} is not valid UTF-8 text (invalid byte at offset {exc.start}); "
                "refusing to rewrite it losslessly",
                details={"path": rel, "offset": exc.start},
            ) from exc
        return text, raw

    async def write_text(
        self,
        path: str,
        text: str,
        *,
        expected_sha256: str | None = None,
        expect_absent: bool = False,
        **checks: Unpack[CommitChecks],
    ) -> int:
        """原子写入文本（07-02）。

        `expected_sha256` / `expect_absent` 用于在提交替换前复核目标版本，关闭
        "读取/观察判断 → 实际替换"之间的并发修改窗口（R2）。取消安全：替换提交
        不可被取消打断，且提交与后续调用方的台账登记之间无 await（见
        `atomic_write_bytes_async`）。
        """
        target = self._workspace.resolve(path)
        data = text.encode("utf-8")
        await atomic_write_bytes_async(
            target, data, expected_sha256=expected_sha256, expect_absent=expect_absent, **checks
        )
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

    async def glob_grouped(self, pattern: str, *, max_files: int = 20_000) -> dict[str, int]:
        """按**直接父目录**统计匹配数，返回 `{显示路径: 数量}`。

        审计 §12 的 R3：`find <dir> -name '*.py' | wc -l` 这种"每个目录多少个 py"
        以前没有原生等价物，模型只能退回 shell，于是踩进 cmd/bash 双层转义。
        分组统计要遍历全部匹配，不能套 `glob()` 的 `limit`——只数前 200 个就
        会给出错误的答案；改用独立的 `max_files` 上限兜底，超过上限时只统计前
        `max_files` 个（这是防御性上限，正常仓库不会触及）。
        """
        matches = await asyncio.to_thread(lambda: sorted(self._workspace.root.glob(pattern)))
        counts: dict[str, int] = {}
        for path in matches[:max_files]:
            parent = self._workspace.display(path.parent)
            counts[parent] = counts.get(parent, 0) + 1
        return counts

    # —— 进程 ——

    async def start(
        self, command: str, *, cwd: str | None = None, sandbox: bool = False
    ) -> ExecHandle:
        """起一条命令，立刻返回句柄。

        注意 `cwd` 仍然受工作区监狱约束——但**命令字符串不受**：想扫 C 盘就在命令里写绝对路径
        （`dir C:\\ /s`），不需要把 `cwd` 设到 `C:\\`。这是刻意的：cwd 是 Agent 的"落点"，
        越界会让 `read_file` 这类相对路径工具失去意义；而绝对路径出现在命令行里，是模型
        明确表达的目标，审批时人看到的就是它。

        `sandbox=True` 时命令经进程级沙箱启动（只能写工作区）。沙箱不可用或初始化失败
        时抛 `ExecError`——绝不降级为裸跑（fail-closed）。
        """
        workdir = self._workspace.resolve(cwd) if cwd else self._workspace.root
        try:
            proc = await spawn(
                command,
                workdir,
                sandbox_workspace=self._workspace.root if sandbox else None,
            )
        except SandboxSetupError as exc:
            raise ExecError(f"命令未执行（进程沙箱初始化失败）：{exc}") from exc
        return ExecHandle(
            command,
            self._workspace.display(workdir),
            proc,
            max_output_chars=self._max_output,
            sandboxed=sandbox,
        )

    async def start_argv(
        self, argv: list[str], *, cwd: str | None = None, sandbox: bool = False
    ) -> ExecHandle:
        """按 argv 数组启动程序，返回同一类句柄。

        `ExecHandle.command` 只用于展示、日志与 job 列表，`shlex.join` 的 POSIX
        引号在 Windows 上读起来可能不习惯，但**绝不参与执行**——真正的参数在
        `proc` 里已经是分开的字符串。宁可展示得朴素一点，也不要为了好看再拼
        一次命令行：那正是这次要消灭的转义风险的来源。

        `sandbox` 与 `start()` 同义：走沙箱，失败/不可用时 fail-closed 抛 `ExecError`。
        """
        workdir = self._workspace.resolve(cwd) if cwd else self._workspace.root
        try:
            proc = await spawn_argv(
                argv,
                workdir,
                sandbox_workspace=self._workspace.root if sandbox else None,
            )
        except SandboxSetupError as exc:
            raise ExecError(f"命令未执行（进程沙箱初始化失败）：{exc}") from exc
        return ExecHandle(
            shlex.join(argv),
            self._workspace.display(workdir),
            proc,
            max_output_chars=self._max_output,
            sandboxed=sandbox,
        )

    async def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout_s: float | None = None,
        cancel: CancelToken | None = None,
        sandbox: bool = False,
    ) -> ExecResult:
        """启动并等到结束；超时就把进程树杀掉并如实报告 `timed_out`。

        需要"超时不杀"的调用方用 `start()` 自己决定——那是 `shell` 工具的路径。
        """
        handle = await self.start(command, cwd=cwd, sandbox=sandbox)
        return await self._wait_and_close(handle, timeout_s=timeout_s, cancel=cancel)

    async def run_argv(
        self,
        argv: list[str],
        *,
        cwd: str | None = None,
        timeout_s: float | None = None,
        cancel: CancelToken | None = None,
        sandbox: bool = False,
    ) -> ExecResult:
        """`run()` 的结构化参数版本，超时/取消/收尸口径逐字一致。"""
        handle = await self.start_argv(argv, cwd=cwd, sandbox=sandbox)
        return await self._wait_and_close(handle, timeout_s=timeout_s, cancel=cancel)

    @staticmethod
    async def _wait_and_close(
        handle: ExecHandle,
        *,
        timeout_s: float | None,
        cancel: CancelToken | None,
    ) -> ExecResult:
        try:
            finished = await handle.wait(timeout_s=timeout_s, cancel=cancel)
        except BaseException:  # 取消或异常：收尸后原样抛出，不留孤儿进程
            await handle.close()
            raise
        # 结束时也走 close()：读协程要收干净，否则每次调用漏三个 Task。
        # 输出缓冲不清空，所以 `result()` 仍然拿得到全量。
        await handle.close()
        return handle.result(timed_out=not finished)


__all__ = [
    "SKIP_DIR_NAMES",
    "ExecError",
    "LocalExecution",
    "UneditableTextError",
    "Workspace",
    "atomic_write_bytes_async",
    "display_path",
    "truncate_middle",
]
