"""Shell 工具族：唯一的 EXEC 级内置能力。

刻意**不**做命令白名单——白名单永远漏，真正的防线是 Permission（mode=ask 时每条命令都要确认）
与工作区监狱。工具的描述里明确告诉模型"没有交互式终端"，否则它会写出 `vim`、`top`、
`git rebase -i` 这类需要 TTY 的命令，然后卡到超时。

## 为什么是三件工具而不是一件

一条命令有**两种结局**，而它们需要模型做完全不同的事：

- 前台结束 → 直接拿到 stdout/stderr/退出码，可以下结论；
- 还没结束 → 要么接着等（丢上下文），要么杀掉（丢掉已经跑掉的时间）。

老实现只有前者：超时即杀。于是"扫 C 盘""装依赖""跑全量测试"这类注定超过一个 `timeout_s`
的命令，模型唯一能做的是重跑并祈祷——而它永远不会更快。所以改成：

    shell(...)                        # 等到 timeout_s；没结束就转后台，返回 job_id
    shell_output(job_id, offsets...)  # 回头读增量输出，进程不受影响
    shell_kill(job_id)                # 不想要了就整树杀掉

三件分开而不是 `shell(action="output")`：`shell_output` 是**只读**的（`DangerLevel.READ`，
`ask` 档位下自动放行），而 `shell` 是 EXEC。合成一个工具就得让"读一下输出"也走审批，
模型会因此放弃轮询，退回去重跑长命令——正是这次要消灭的行为。
"""

from __future__ import annotations

import os

from pydantic import BaseModel, Field

from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.platform.infrastructure.execution.base import ExecResult
from universal_agent.platform.infrastructure.execution.handles import (
    ExecHandle,
    ExecRegistry,
    OutputSlice,
)
from universal_agent.platform.infrastructure.execution.local import LocalExecution
from universal_agent.security.policy.permission import DangerLevel

# 一次读取的展示上限下限：太小的分页会让模型为了看清一条报错而翻十次。
_MIN_READ = 512

# "起了个壳就死"的耗时门槛。真要跑起来，光是进程创建 + 一次 write 就过去了。
# 低于这个值又没有任何输出，说明它拿到控制权之前就被掐断了。
_BLOCKED_MAX_MS = 300


class ShellArgs(BaseModel):
    command: str = Field(description="要执行的 shell 命令，非交互式")
    cwd: str | None = Field(default=None, description="工作目录（相对工作区根），默认根目录")
    timeout_s: float = Field(
        default=120.0,
        ge=0,
        le=600,
        description=(
            "最多等多少秒。0 = 不等待，立刻转后台。"
            "预计跑很久的命令（扫描磁盘、装依赖、全量测试）先给 30 左右，转后台后再轮询输出。"
        ),
    )


class ShellOutputArgs(BaseModel):
    job_id: str = Field(description="shell 返回的 job_id，形如 sh_1a2b3c4d")
    stdout_offset: int = Field(
        default=0, ge=0, description="上一次返回的 next_stdout_offset，原样传回；从头读填 0"
    )
    stderr_offset: int = Field(
        default=0, ge=0, description="上一次返回的 next_stderr_offset，原样传回；从头读填 0"
    )
    limit: int | None = Field(
        default=None, ge=_MIN_READ, le=60_000, description="本次每条流最多返回多少字符"
    )


class ShellKillArgs(BaseModel):
    job_id: str = Field(description="要终止的 job_id")


def _blocked_hint(result: ExecResult) -> list[str]:
    """识别"子进程根本没被允许启动"，并明确劝止重试。

    为什么要专门判这一种：它看起来像一个普通的失败（非零退出码），于是模型最自然的
    反应是换一条命令再试——`curl` 失败就试 `ping`，再试 `powershell`。而这类失败与
    命令内容毫无关系，重试只会把一次控件糟蹋成五次工具调用，最后得出"这个环境不可用"
    这种既正确又没用的结论。

    判据是三者同时成立：非零退出、stdout 与 stderr 都为空、耗时极短。真实程序失败
    几乎总会说点什么（哪怕只有一个换行），因为失败信息是它自己写的；而进程在拿到
    控制权之前被掐断时，一个字都写不出来，耗时也只有进程创建那几十毫秒。
    """
    if result.exit_code == 0 or result.timed_out:
        return []
    if result.stdout.strip() or result.stderr.strip():
        return []
    if result.duration_ms > _BLOCKED_MAX_MS:
        return []
    return [
        f"⚠ 这条命令以退出码 {result.exit_code} 结束，只用了 {result.duration_ms}ms，"
        "stdout 和 stderr 都是空的。",
        "这个形态通常不是命令写错了，而是**子进程没有被允许启动**：上层沙箱或作业对象限制了"
        "进程创建，或该可执行文件没有执行权限。换 curl / ping / powershell 会得到一模一样的结果。",
        "不要再换写法重试。直接把这个现象告诉用户，并建议他把本程序放在普通桌面/终端环境"
        "（例如自己双击启动）里再试。",
    ]


# cmd.exe 上"把 `;` 当命令分隔符"留下的指纹。
# `invalid trailing option` 是 head 这类 coreutils 拿到 `-20;` 这种畸形参数时说的话；
# `URL rejected: Bad hostname` 是 curl 把 `;` 后面的词当成了第二个 URL。
# 这两种错误只在命令行**跨了方言**时出现，正常写错参数不会长这样。
_CMD_MISUSE_SIGNS = (
    "invalid trailing option",
    "URL rejected: Bad hostname",
    "is not recognized as an internal or external command",
)


def _syntax_hint(result: ExecResult, command: str) -> list[str]:
    """识别"bash 语法撞上 cmd.exe"，并直接给出改法。

    `_shell_syntax_note()` 是**预防**（写在工具描述里，靠模型读到并照做）；
    这一层是**兜底**：模型没读、读了没记住、或者习惯性写了 `;`，都在这里被接住。
    区别在于它是确定性的——只要失败特征对上就一定会提示，不依赖模型对描述的理解。

    判据刻意收窄：命令里得真有 `;` 或反引号，且输出里要有 cmd 方言冲突的具体指纹。
    宁可漏报（模型自己会重试）也不要误报——把普通参数错误说成方言问题，
    会让模型去改一个本来没问题的写法。
    """
    if os.name != "nt" or result.exit_code == 0:
        return []
    if ";" not in command and "`" not in command:
        return []
    blob = result.stdout + result.stderr
    if not any(sign in blob for sign in _CMD_MISUSE_SIGNS):
        return []
    return [
        "⚠ 这条命令混用了 bash 语法，但本机 shell 是 cmd.exe：",
        "cmd 里 `;` **不是**命令分隔符，而是参数分隔——后面的词会被并进前一条命令的参数里"
        "（上面的 `URL rejected` / `invalid trailing option` 就是这么来的）；"
        "反引号不做命令替换，`$?` 取不到值。",
        "改法：用 `&` 或 `&&` 串联，退出码用 `%errorlevel%`，按 cmd 语法重写一次即可，"
        '不需要换思路。真要写 bash 就显式 `bash -lc "..."`。',
    ]


def _render(slice_: OutputSlice, stream: str) -> list[str]:
    """把一条流的切片渲染成"给模型看的文本 + 明确的下一页位置"。

    起点由 `slice_.offset - len(text)` 反推，不由调用方传：传进来的 offset 可能是
    "被钳到末尾之前"的值，和实际渲染出的那一段对不上，模型就会看到自相矛盾的区间。
    """
    start = slice_.offset - len(slice_.text)
    end = slice_.offset
    lines = [f"{stream}（本次 {start}→{end} / 共 {slice_.total} 字符）:"]
    if slice_.dropped > 0 and start <= slice_.dropped:
        # 只在这一页确实丢了开头时才说，否则每页都提一次噪音。
        lines.append(
            f"  [开头 {slice_.dropped} 字符因缓冲上限已丢弃，从第 {slice_.dropped} 字符开始]"
        )
    body = slice_.text.rstrip()
    lines.append(body if body else "  (空)")
    if slice_.truncated:
        lines.append(f"  [本页被 limit 截断，还有 {slice_.total - end} 字符可读]")
    return lines


def _idle_hint(out: OutputSlice, err: OutputSlice, running: bool) -> list[str]:
    """进程还在跑但一个字都没产出时，最可能的不是"卡住了"，而是块缓冲。

    非 TTY 时 libc 与 Python 的 stdout 都是块缓冲（约 4~8KB），`print` 之后不 flush
    就看不见。这个现象在模型眼里等于"命令没反应"，于是它会去改一条其实完全正常的命令——
    所以必须在这里说清楚，并给出可操作的解法。
    """
    if not running or out.total or err.total:
        return []
    return [
        "提示：还没有任何输出。非 TTY 下很多程序把 stdout 缓冲着（Python 默认块缓冲约 8KB），"
        "不是卡住。想实时看到进度：python 加 -u、其它程序可试 stdbuf -oL，"
        "或让命令自己定期 flush。"
    ]


def _recommend(handle: ExecHandle, out: OutputSlice, err: OutputSlice) -> list[str]:
    tips = [
        f'继续读: shell_output(job_id="{handle.id}", stdout_offset={out.offset}, '
        f"stderr_offset={err.offset})",
        f'终止它: shell_kill(job_id="{handle.id}")',
    ]
    return tips


def _shell_syntax_note() -> str:
    """告诉模型"这里是哪个 shell"。

    不写这段的代价是实测出来的：模型按 bash 习惯写
    `curl ... ; echo `exit=$?``，而 Windows 上调的是 `%COMSPEC%`（cmd.exe），
    它**不把 `;` 当命令分隔符，而是当参数分隔符**——于是 curl 收到 `;`、`echo`、
    `` `exit=$?` `` 三个"额外 URL"，`-w` 对每个 URL 各打印一次，输出变成八行噪音、
    退出码 3（URL 格式错）；`head -20;` 则收到带分号的畸形参数，报
    `invalid trailing option`。

    两次失败都被读成了"networking 有问题"，而真实原因是"换了 shell 却没换语法"。
    所以这里必须把差异写在工具描述里——模型看不到我们用的是 cmd。
    """
    if os.name != "nt":
        return "Shell 是 /bin/sh 语义：`;` 串联、`$?` 取退出码、反引号做命令替换。"
    return (
        "⚠ 本机 shell 是 %COMSPEC%（Windows 上是 cmd.exe），**不是 bash**：\n"
        "- 串联命令用 `&` 或 `&&`，**不要用 `;`**——cmd 把 `;` 当参数分隔，"
        "命令会收到畸形参数（实战踩过：`curl URL; echo x` 让 curl 把 `echo`、`x` "
        "当成额外的 URL 去解析，输出一堆 `URL rejected` / `unknown host`，"
        "看起来像网络故障）。\n"
        "- 退出码用 `%errorlevel%`，不是 `$?`；反引号不做命令替换。\n"
        '- 需要 bash/POSIX 语法就显式跑 `bash -lc "..."`（装了 Git Bash 时可用），'
        "并把内部引号换成 `'` 以免和 cmd 的引号规则打架。"
    )


def build_shell_tools(
    execution: LocalExecution, jobs: ExecRegistry | None = None
) -> list[ToolDefinition]:
    """装配 `shell` / `shell_output` / `shell_kill`。

    三件共用**同一个** `ExecRegistry`。分成三次 `build_*` 调用再各自 new 一个注册表，
    会让 `shell_output` 永远找不到 `shell` 开的句柄，而现象是"模型说这个 job 不存在"。
    """
    registry = jobs or ExecRegistry()

    async def shell(ctx: ToolContext, args: ShellArgs) -> ToolOutcome:
        handle = await execution.start(args.command, cwd=args.cwd)
        try:
            finished = await handle.wait(timeout_s=args.timeout_s, cancel=ctx.cancel)
        except BaseException:
            # 两条取消路径都要收尸：`Cancelled`（用户按了停止）与 `asyncio.CancelledError`
            # （executor 掐掉本任务）。句柄刻意不自杀，谁取消谁负责杀——漏掉一条就是
            # "用户点了停止，机器还在满载"。
            await handle.close()
            raise

        if finished:
            result = handle.result()
            await handle.close()
            chunks: list[str] = [f"exit_code: {result.exit_code} ({result.duration_ms} ms)"]
            if result.stdout.strip():
                chunks.append(f"stdout:\n{result.stdout.rstrip()}")
            if result.stderr.strip():
                chunks.append(f"stderr:\n{result.stderr.rstrip()}")
            if result.truncated:
                chunks.append(
                    "[输出超出上限，中段已省略；需要完整内容请把命令结果写进文件再 read_file]"
                )
            chunks.extend(_blocked_hint(result))
            chunks.extend(_syntax_hint(result, args.command))
            return ToolOutcome(
                content="\n".join(chunks),
                is_error=result.exit_code != 0,
                value={
                    "status": "exited",
                    "exit_code": result.exit_code,
                    "duration_ms": result.duration_ms,
                    "truncated": result.truncated,
                },
            )

        # —— 没结束：转后台。进程仍在跑，输出还在长 ——
        out, err = handle.read()
        if not registry.add(handle):
            # 槽位满了：宁可杀掉并说清，也不留一个模型再也读不到的进程在后台空转。
            await handle.close()
            return ToolOutcome(
                content=(
                    f"后台命令数已达上限（{registry.max_jobs} 条），这条命令已被终止。\n"
                    f"先 shell_kill 结束一条，或把 timeout_s 调大重跑。\n"
                    f"它已经产出的输出：\n"
                    + "\n".join(_render(out, "stdout") + _render(err, "stderr"))
                ),
                is_error=True,
                code=str(ErrorCode.TOOL_BLOCKED),
                value={"status": "killed", "reason": "exec registry full"},
            )

        lines = [
            f"[未结束] {args.timeout_s:g}s 内没有退出，已转入后台，进程仍在运行。",
            f"job_id: {handle.id}   pid: {handle.pid}   cwd: {handle.cwd}   "
            f"已运行 {handle.elapsed_s:.1f}s",
            "输出是「到目前为止」的快照，进程还在写；不要因此判断命令失败。",
            "",
            *_render(out, "stdout"),
            *_render(err, "stderr"),
            *_idle_hint(out, err, handle.running),
            "",
            *_recommend(handle, out, err),
        ]
        return ToolOutcome(
            content="\n".join(lines),
            is_error=False,
            value={
                "status": "running",
                "job_id": handle.id,
                "pid": handle.pid,
                "elapsed_s": round(handle.elapsed_s, 1),
                "next_stdout_offset": out.offset,
                "next_stderr_offset": err.offset,
            },
        )

    async def shell_output(ctx: ToolContext, args: ShellOutputArgs) -> ToolOutcome:
        handle = registry.get(args.job_id)
        if handle is None:
            # 分不清是"跑了但被挤出"还是"根本没这个 id"，如实说两种可能。
            return ToolOutcome(
                content=(
                    f"没有 id 为 {args.job_id!r} 的后台命令。可能原因："
                    "命令在前台就已经结束（那时输出直接在 shell 的返回里）、"
                    f"已被挤出（最多保留 {registry.max_jobs} 条）、或 id 拼错。"
                ),
                is_error=True,
                code=str(ErrorCode.TOOL_NOT_FOUND),
            )

        out, err = handle.read(
            stdout_offset=args.stdout_offset,
            stderr_offset=args.stderr_offset,
            limit=args.limit,
        )
        status_line = (
            f"status: running   pid: {handle.pid}   已运行 {handle.elapsed_s:.1f}s"
            if handle.running
            else f"status: exited   exit_code: {handle.exit_code}   "
            f"共运行 {handle.duration_ms / 1000:.1f}s"
        )
        lines = [status_line, ""]
        lines.extend(_render(out, "stdout"))
        lines.extend(_render(err, "stderr"))
        lines.extend(_idle_hint(out, err, handle.running))
        if handle.running or out.truncated or err.truncated:
            lines.append("")
            lines.extend(_recommend(handle, out, err))
        return ToolOutcome(
            content="\n".join(lines),
            is_error=False,
            value={
                "status": handle.status,
                "job_id": handle.id,
                "pid": handle.pid,
                "exit_code": handle.exit_code,
                "next_stdout_offset": out.offset,
                "next_stderr_offset": err.offset,
            },
        )

    async def shell_kill(ctx: ToolContext, args: ShellKillArgs) -> ToolOutcome:
        handle = registry.get(args.job_id)
        if handle is None:
            return ToolOutcome(
                content=f"没有 id 为 {args.job_id!r} 的后台命令，无需终止。",
                is_error=True,
                code=str(ErrorCode.TOOL_NOT_FOUND),
            )
        was_running = handle.running
        await handle.kill()
        # 报"终止后的真实结局"而不是"我杀成功了"：进程可能在我们动手之前就自己结束了。
        lines = [
            f"{'已终止' if was_running else '这条命令此前已经结束'}: {handle.id}",
            f"exit_code: {handle.exit_code}   共运行 {handle.duration_ms / 1000:.1f}s",
        ]
        tail_start = max(0, handle.stdout_size - 2_000)
        out, _ = handle.read(stdout_offset=tail_start)
        if out.text.strip():
            lines.append(f"stdout 最后一段（{tail_start}→{out.offset}）:\n{out.text.rstrip()}")
        return ToolOutcome(
            content="\n".join(lines),
            is_error=False,
            value={
                "status": handle.status,
                "job_id": handle.id,
                "exit_code": handle.exit_code,
                "was_running": was_running,
            },
        )

    return [
        ToolDefinition(
            name="shell",
            priority=8,
            category="shell",
            always_visible=True,
            description=(
                "执行非交互式 shell 命令并返回 stdout/stderr/退出码。"
                "没有 TTY：不要用 vim/top/需要交互输入的命令。\n"
                "在 timeout_s 内结束就直接返回结果；没结束会**转入后台继续跑**并返回 job_id，"
                "之后的输出用 shell_output 读、不想要了用 shell_kill。"
                "预计很慢的命令把 timeout_s 设小一点（如 30）直接转后台，不要靠调大超时硬等。\n"
                "cwd 只能在当前工作区内；要访问工作区外的绝对路径（如 C:\\），"
                "直接写进命令里。\n" + _shell_syntax_note()
            ),
            args_model=ShellArgs,
            handler=shell,
            danger=DangerLevel.EXEC,
            # 工具自己用 args.timeout_s 让步，executor 不再设外层超时——
            # 两层超时数值相近时必然冲突，而冲突的结果是"命令被外层掐死但句柄还活着"。
            timeout_s=None,
            world="computer",
        ),
        ToolDefinition(
            name="shell_output",
            priority=9,
            category="shell",
            always_visible=True,
            description=(
                "读取后台命令的输出。传上一次返回的 next_stdout_offset / next_stderr_offset "
                "就能从上次读到的地方继续（进程不受影响）。"
                "返回里带 status：running 表示还在跑，exited 表示已结束。"
            ),
            args_model=ShellOutputArgs,
            handler=shell_output,
            danger=DangerLevel.READ,
            # 只读、无副作用，可以和多条 shell_output 并行轮询。
            concurrency_safe=True,
            # 它本身就能分页：让它再落盘一次，模型读到的还是"预览 + 去哪拿"，
            # 游标反而被埋在文件里。同 `read_file` 的理由。
            spillable=False,
            world="computer",
        ),
        ToolDefinition(
            name="shell_kill",
            priority=10,
            category="shell",
            always_visible=True,
            description=(
                "终止一条后台命令的整个进程树（含它的子进程），并返回最后的输出片段。"
                "确认这条命令不需要了再用。"
            ),
            args_model=ShellKillArgs,
            handler=shell_kill,
            danger=DangerLevel.EXEC,
            world="computer",
        ),
    ]


__all__ = [
    "ShellArgs",
    "ShellKillArgs",
    "ShellOutputArgs",
    "build_shell_tools",
]
