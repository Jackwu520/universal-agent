"""可观察的子进程句柄：让"超时"不再等于"杀掉重跑"。

## 为什么需要这一层

以前 `LocalExecution.run()` 是 `create_subprocess_shell` + `communicate()`：一次性收全量输出，
超时就把进程树杀掉。于是模型遇到一条跑不完的命令（全盘扫描、装依赖、跑测试）时，
唯一的选项是"重跑一遍，祈祷这次快点"——而它永远不会快。

`ExecHandle` 把"启动"和"等待"拆开：

    handle = await execution.start("扫描 C 盘")   # 立刻拿到，进程已在跑
    await handle.wait(timeout_s=120)              # 等到超时就不等了
    handle.read(stdout_offset=0)                  # 但输出一条都没丢，还能接着读

这样一来 `shell` 的两种结局（前台结束 / 转后台继续）是**同一条路径产生的**，
不是两份实现——这是 dsh `ShellExecution` 的形状（`packages/shell/shell/src/types.ts`）。

## 三个容易写错的地方

1. **必须持续读管道。** 进程的 stdout 是操作系统级的缓冲区（Windows 管道默认约 4KB），
   没人读就会写阻塞，进程卡在 `printf` 上假装自己在跑。所以起读协程是必须的，
   不是"为了拿输出"。
2. **缓冲上限要剪头不剪尾。** 日志的意义在尾部（错误最后发生），所以超出上限时丢最旧的，
   并记下丢了多少字符。读取偏移是**逻辑位置**，不因为丢弃而回退——否则模型第二次读
   会拿到重复内容，还以为进程重跑了。
3. **两条流各有游标。** stdout 与 stderr 是两条独立的管道，产出速率天然不同步，
   所以读取接口不能是 `read(offset)` 一个参数。早期版本用一个共用 offset，
   结果读完 stderr 之后 stdout 的进度就被覆盖了，模型每次都在重读。
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import secrets
import time
from dataclasses import dataclass
from typing import Any

from universal_agent.kernel.cancel import (
    Cancelled,
    CancelToken,
)
from universal_agent.tool.execution.base import ExecResult
from universal_agent.tool.execution.output import (
    StreamDecoder,
    truncate_middle,
)
from universal_agent.tool.execution.process import terminate

# 进程创建失败的典型形态：exit 5（Access denied）+ 双流全空 + 极短时长。
# 真实命令失败几乎总会留下点什么——cmd 对不存在的命令也会往 stderr 写错误。
# 这个形态多半说明"进程根本没被创建"（程序从受限环境启动，系统拒绝它 spawn
# 子进程），必须把话说明白，否则模型会把 exit 5 当成命令写错、反复换命令重试
# （2026-12-22 桌面版真实故障：后端从受限会话拉起，所有 shell 一律 exit 5）。
_SPAWN_DENIED_EXIT = 5
_SPAWN_DENIED_MAX_MS = 5_000
_SPAWN_DENIED_HINT = (
    "[诊断] 这条命令以退出码 5 结束且没有任何输出——cmd.exe 很可能根本没有被"
    "创建（Access denied），不是命令本身写错了：换 cmd /c、powershell 或其他命令"
    "结果会完全一样。常见根因是程序从受限环境启动，系统策略拒绝它创建子进程。"
    "请勿重试；把这条诊断报告给用户，并建议用正常方式（双击 start.bat）重启程序后再试。"
)
# 沙箱内版本的同一形态：命令确实是在受限令牌 + Low 完整性下启动的，exit 5 + 双流全空
# 通常意味着进程在沙箱里没能起来（宿主注入的 DLL 在 Low 完整性下无法加载，或沙箱策略
# 拒绝该可执行文件），不是命令写错，也不该套用"重启程序"那条旧提示。
_SANDBOX_SPAWN_DENIED_HINT = (
    "[诊断] 这条沙箱内的命令以退出码 5 结束且没有任何输出——进程很可能没有在沙箱里"
    "启动（受限令牌 / Low 完整性下宿主注入的 DLL 无法加载，或沙箱策略拒绝了该可执行"
    "文件），不是命令本身写错了。请检查 UA_SHELL_SANDBOX 配置，或换一个正常环境重试；"
    "不要把退出码 5 当成命令语法问题反复改命令。"
)


@dataclass(frozen=True, slots=True)
class OutputSlice:
    """一次读取的结果，带"下一次从哪读"。

    `offset` 是**逻辑字符位置**，不是缓冲区下标。缓冲区会从头部丢弃旧内容，
    但 offset 不因此回退——否则模型第二次读会拿到重复内容，还以为进程重跑了。
    """

    text: str
    # 下一次读取要传的位置（已含本次读到的长度）。
    offset: int
    # 到目前为止已经被丢弃的累计字符数。非 0 时模型必须知道"开头缺了一段"。
    dropped: int
    # 本次返回因为单次上限被裁剪：后面还有，继续用 `offset` 读。
    truncated: bool
    # 这条流累计产出过多少字符（含已丢弃）。用来回答"还剩多少没读"。
    total: int


class _Stream:
    """一条输出流的保留缓冲。

    刻意不用 `bytearray` 拼接：日志切分点是字符边界，按字节切会把 UTF-8 三字节的汉字
    劈成两半，之后怎么补救都是乱码。`StreamDecoder` 保证进这里的已经是完整字符。
    """

    __slots__ = ("_cap", "_chunks", "_dropped", "_size")

    def __init__(self, cap: int) -> None:
        self._chunks: list[str] = []
        self._size = 0  # 累计产出，含已丢弃
        self._dropped = 0  # 已从头部丢弃
        self._cap = cap

    @property
    def size(self) -> int:
        return self._size

    @property
    def dropped(self) -> int:
        return self._dropped

    def text(self) -> str:
        return "".join(self._chunks)

    def append(self, chunk: str) -> None:
        if not chunk:
            return
        self._chunks.append(chunk)
        self._size += len(chunk)
        overflow = self._size - self._dropped - self._cap
        while overflow > 0 and self._chunks:
            head = self._chunks[0]
            if len(head) <= overflow:
                self._chunks.pop(0)
                self._dropped += len(head)
                overflow -= len(head)
            else:
                self._chunks[0] = head[overflow:]
                self._dropped += overflow
                overflow = 0

    def read(self, offset: int, limit: int) -> OutputSlice:
        # 逻辑起点取"请求位置"与"已被丢弃位置"的较大者；越过末尾就钳到末尾，
        # 于是模型传了个错位置只会读到空，不会永远读不到也不敢重来。
        start = max(0, offset, self._dropped)
        if start > self._size:
            start = self._size
        text = self.text()[start - self._dropped :]
        truncated = len(text) > limit
        if truncated:
            text = text[:limit]
        return OutputSlice(
            text=text,
            offset=start + len(text),
            dropped=self._dropped,
            truncated=truncated,
            total=self._size,
        )


class ExecHandle:
    """一条正在跑（或已结束）的命令。只由 `LocalExecution.start()` 创建。"""

    def __init__(
        self,
        command: str,
        cwd: str,
        proc: asyncio.subprocess.Process,
        *,
        max_output_chars: int = 30_000,
        sandboxed: bool = False,
    ) -> None:
        self.id = f"sh_{secrets.token_hex(4)}"
        self.command = command
        self.cwd = cwd
        self.pid = proc.pid
        self.exit_code: int | None = None
        self.started_at = time.monotonic()
        self.duration_ms = 0
        # 这条命令是否经进程沙箱启动：只影响 exit 5 空输出时的诊断口径。
        self.sandboxed = sandboxed

        self._proc = proc
        self._max_output = max_output_chars
        # 保留上限是展示上限的 4 倍：留出"模型落后几轮再读"的余量。
        cap = max(4_096, max_output_chars * 4)
        self._out = _Stream(cap)
        self._err = _Stream(cap)
        self._done = asyncio.Event()
        self._out_task = asyncio.create_task(self._pump(proc.stdout, self._out))
        self._err_task = asyncio.create_task(self._pump(proc.stderr, self._err))
        self._monitor = asyncio.create_task(self._wait_exit())

    # —— 状态 ——

    @property
    def running(self) -> bool:
        return self.exit_code is None

    @property
    def status(self) -> str:
        return "running" if self.running else "exited"

    @property
    def elapsed_s(self) -> float:
        return (time.monotonic() - self.started_at) if self.running else self.duration_ms / 1000

    @property
    def stdout_size(self) -> int:
        return self._out.size

    @property
    def stderr_size(self) -> int:
        return self._err.size

    # —— 输出 ——

    async def _pump(self, stream: asyncio.StreamReader | None, sink: _Stream) -> None:
        if stream is None:  # pragma: no cover - spawn 总是带 PIPE
            return
        decoder = StreamDecoder(sink.append)
        while True:
            chunk = await stream.read(4_096)
            if not chunk:
                decoder.close()
                return
            decoder.feed(chunk)

    def read(
        self,
        *,
        stdout_offset: int = 0,
        stderr_offset: int = 0,
        limit: int | None = None,
    ) -> tuple[OutputSlice, OutputSlice]:
        """读 stdout / stderr。两个 offset 分别是上一次返回的 `offset`。

        两条流分开传，因为它们各自前进——见模块文档第 3 条。
        """
        cap = limit or self._max_output
        return (
            self._out.read(stdout_offset, cap),
            self._err.read(stderr_offset, max(1_024, cap // 2)),
        )

    # —— 生命周期 ——

    async def _wait_exit(self) -> None:
        try:
            code = await self._proc.wait()
            # 进程退出后把管道里剩下的部分读完，否则最后一段输出会丢。
            await asyncio.gather(self._out_task, self._err_task, return_exceptions=True)
            self.exit_code = code
        finally:
            self.duration_ms = int((time.monotonic() - self.started_at) * 1000)
            self._done.set()

    async def wait(
        self, *, timeout_s: float | None = None, cancel: CancelToken | None = None
    ) -> bool:
        """等进程结束。

        - 返回 `True` —— 真的结束了（`exit_code` 一定有值）。
        - 返回 `False` —— 等到超时还在跑，**进程没有被杀**，调用方决定是留还是杀。
        - 抛 `Cancelled` —— 调用方被取消。**句柄不会自杀**，调用方必须先 `close()`，
          否则取消之后机器还在满载——这正是老的超时实现必须显式杀进程的原因。
        """
        if cancel is not None:
            cancel.raise_if_cancelled()
        done_wait = asyncio.ensure_future(self._done.wait())
        # 用 `Future[Any]` 而不是 `Future[object]`：`ensure_future` 返回的是 `Task[T]`，
        # 而 `set[...]` 对元素类型**不变**（不是协变），`Task[bool]` 塞不进
        # `set[Future[object]]`。这里只关心"谁先完成"，不关心返回值。
        waiters: set[asyncio.Future[Any]] = {done_wait}
        cancel_wait: asyncio.Future[None] | None = None
        if cancel is not None:
            cancel_wait = asyncio.ensure_future(cancel.wait())
            waiters.add(cancel_wait)
        try:
            done, _ = await asyncio.wait(
                waiters, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED
            )
            # 取消优先于"刚好结束"：用户按下停止之后，这次调用不该返回成功。
            if cancel_wait is not None and cancel_wait in done and cancel is not None:
                raise Cancelled(cancel)
            return bool(done)
        finally:
            for waiter in waiters:
                if not waiter.done():
                    waiter.cancel()

    async def kill(self) -> None:
        """终止整个进程树并等它落定。幂等。"""
        await terminate(self._proc)
        if not self._done.is_set():
            # 进程被强杀时 `_monitor` 会把 done 置位；这里兜底等它，避免返回时输出还在路上。
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._done.wait(), timeout=5)

    async def close(self) -> None:
        """释放句柄：还在跑就杀掉，然后收掉读协程。输出缓冲不清空——调用方还要读。"""
        await self.kill()
        for task in (self._monitor, self._out_task, self._err_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(self._monitor, self._out_task, self._err_task, return_exceptions=True)

    def result(self, *, timed_out: bool = False) -> ExecResult:
        """把当前累积的输出折成一次性结果，口径与旧的 `run()` 完全一致。

        `timed_out=True` 时退出码**强制**报 -1：那条进程是**我们**杀的，`taskkill` 会给出自己的
        退出码（Windows 上是 1），把它透传出去模型会以为"命令自己失败了"，从而去改一条
        根本没试完的命令。
        """
        stdout, t1 = truncate_middle(self._out.text(), self._max_output)
        stderr, t2 = truncate_middle(self._err.text(), self._max_output // 2)
        exit_code = -1 if timed_out or self.exit_code is None else self.exit_code
        if (
            exit_code == _SPAWN_DENIED_EXIT
            and not stdout.strip()
            and not stderr.strip()
            and self.duration_ms < _SPAWN_DENIED_MAX_MS
        ):
            stderr = _SANDBOX_SPAWN_DENIED_HINT if self.sandboxed else _SPAWN_DENIED_HINT
        return ExecResult(
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            timed_out=timed_out,
            duration_ms=self.duration_ms or int((time.monotonic() - self.started_at) * 1000),
            truncated=t1 or t2 or self._out.dropped > 0 or self._err.dropped > 0,
        )


class ExecRegistry:
    """本进程里所有"还在跑"的命令。给模型一个可以回头读的把手。

    刻意**不是**持久化的：进程退出就全丢。跨重启续跑需要的是任务快照，不是一张字典
    （同 `task/jobs.py` 的边界说明）。
    """

    def __init__(self, *, max_jobs: int = 8) -> None:
        self._handles: dict[str, ExecHandle] = {}
        self._order: list[str] = []
        self._max_jobs = max_jobs

    @property
    def max_jobs(self) -> int:
        return self._max_jobs

    def add(self, handle: ExecHandle) -> bool:
        """登记一个句柄。满了先挤掉已结束的；仍然满员返回 `False`（不抛异常）。

        只在**满员时**才清已结束的句柄：模型跑完一条命令后紧接着要读它的输出，
        如果每次 `add` 都清一遍，那条刚结束的命令会在下一条 `shell` 之后凭空消失。
        """
        if len(self._handles) >= self._max_jobs:
            self._evict_finished()
            if len(self._handles) >= self._max_jobs:
                return False
        self._handles[handle.id] = handle
        self._order.append(handle.id)
        return True

    def get(self, job_id: str) -> ExecHandle | None:
        return self._handles.get(job_id)

    def list(self) -> builtins.list[ExecHandle]:
        # 返回类型必须写 `builtins.list`：方法自己就叫 `list`，类作用域里的 `list`
        # 解析到的是这个方法而不是内建类型，`-> list[ExecHandle]` 会让类型检查报
        # "Function is not valid as a type"。
        return [self._handles[job_id] for job_id in self._order if job_id in self._handles]

    def running(self) -> builtins.list[ExecHandle]:
        return [handle for handle in self.list() if handle.running]

    def _evict_finished(self) -> None:
        for job_id in [j for j in self._order if j in self._handles]:
            if not self._handles[job_id].running:
                self.discard(job_id)

    def discard(self, job_id: str) -> None:
        self._handles.pop(job_id, None)
        if job_id in self._order:
            self._order.remove(job_id)

    async def kill(self, job_id: str) -> bool:
        handle = self._handles.get(job_id)
        if handle is None:
            return False
        await handle.kill()
        return True

    async def close_all(self) -> None:
        handles = list(self._handles.values())
        self._handles.clear()
        self._order.clear()
        await asyncio.gather(*(handle.close() for handle in handles), return_exceptions=True)


__all__ = ["ExecHandle", "ExecRegistry", "OutputSlice"]
