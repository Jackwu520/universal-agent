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
from collections.abc import Callable

from pydantic import BaseModel, Field

from universal_agent.kernel.cancel import CancelToken
from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.execution.base import ExecResult
from universal_agent.tool.execution.handles import (
    ExecHandle,
    ExecRegistry,
    OutputSlice,
)
from universal_agent.tool.execution.local import (
    ExecError,
    LocalExecution,
)
from universal_agent.tool.execution.shells import (
    ShellEnvironment,
    ShellKind,
    detect_shell_environment,
    shell_argv,
)
from universal_agent.tool.types import (
    ResultPolicy,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

# 一次读取的展示上限下限：太小的分页会让模型为了看清一条报错而翻十次。
_MIN_READ = 512

# "起了个壳就死"的耗时门槛。真要跑起来，光是进程创建 + 一次 write 就过去了。
# 低于这个值又没有任何输出，说明它拿到控制权之前就被掐断了。
_BLOCKED_MAX_MS = 300


class ShellArgs(BaseModel):
    command: str = Field(description="要执行的 shell 命令，非交互式")
    cwd: str | None = Field(default=None, description="工作目录（相对工作区根），默认根")
    timeout_s: float = Field(
        default=120.0,
        ge=0,
        le=600,
        description=(
            "最多等多少秒。0 = 不等待，立刻转后台。"
            "慢命令（扫描磁盘、装依赖、全量测试）先给 30 左右，转后台后再轮询输出。"
        ),
    )
    shell: ShellKind = Field(
        default=ShellKind.AUTO,
        description=(
            "解释器：auto=本机默认（Windows cmd / POSIX sh）；也可显式选 cmd/powershell/bash/sh"
            "（直接以 argv 启动，不再经外层 cmd，适合必须写 bash 语法或引号会被吃掉的场景）。"
        ),
    )


class ExecArgvArgs(BaseModel):
    argv: list[str] = Field(
        min_length=1,
        description=(
            "程序与参数数组，如 ['git', 'status', '--short']；"
            "不经任何 shell 解析（空格、中文、$、引号都是普通字符）。"
        ),
    )
    cwd: str | None = Field(default=None, description="工作目录（相对工作区根），默认根")
    timeout_s: float = Field(
        default=120.0,
        ge=0,
        le=600,
        description="最多等多少秒；0 = 立刻转后台（语义同 shell）。",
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


def _exit_class(exit_code: int) -> str:
    """把退出码分成三类，避免把"进程跑起来后崩了"误报成"没被允许启动"。

    - `crash`：Windows 的 NTSTATUS（最高位为 1，如 `0xC0000409`）、POSIX 的
      负信号码与 shell 约定的 `128+n`。这些都是**进程已经拿到控制权**之后的
      异常退出，通常来自可执行文件本身或其依赖（实例：Oracle javapath shim
      查 MSI 失败后 `__fastfail`），不是权限问题。
    - `launch_denied`：其余退出码（普通小正整数）。这只是**候选**，
      还要配合"零输出 + 极短耗时"才下结论；不满足时交给模型自己判断。

    **权限策略的拒绝不在这里**：那发生在 `ToolExecutor` 的权限判定阶段，进程根本
    没启动，返回的是带 `TOOL_BLOCKED` 的 `ToolOutcome`，不会走到这条提示。
    """
    if exit_code < 0:
        return "crash"
    unsigned = exit_code & 0xFFFFFFFF
    if unsigned >= 0x80000000:
        return "crash"
    if 128 <= exit_code <= 192:
        return "crash"
    return "launch_denied"


def _blocked_hint(result: ExecResult) -> list[str]:
    """识别"子进程根本没被允许启动"，并明确劝止重试。

    为什么要专门判这一种：它看起来像一个普通的失败（非零退出码），于是模型最自然的
    反应是换一条命令再试——`curl` 失败就试 `ping`，再试 `powershell`。而这类失败与
    命令内容毫无关系，重试只会把一次控件糟蹋成五次工具调用，最后得出"这个环境不可用"
    这种既正确又没用的结论。

    判据是四者同时成立：普通小退出码、stdout 与 stderr 都为空、耗时极短、
    且不是进程异常退出码。真实程序失败几乎总会说点什么（哪怕只有一个换行），
    因为失败信息是它自己写的；而进程在拿到控制权之前被掐断时，一个字都写不出来，
    耗时也只有进程创建那几十毫秒。

    审计 §12 的 R4：旧版把 `0xC0000409`（NTSTATUS fast-fail）也算进来，给出的
    "子进程未被允许启动 / 别重试 / 换环境"方向完全错误。这里只做**判据修正**，
    不新增针对某一种报错的提示——异常退出时干脆不提示，让退出码自己说话。
    """
    if result.exit_code == 0 or result.timed_out:
        return []
    if _exit_class(result.exit_code) != "launch_denied":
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


def _syntax_hint(result: ExecResult, command: str, shell: ShellKind = ShellKind.AUTO) -> list[str]:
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
    # 显式选了 bash/sh 时，';' 是合法的，不能再说"本机 shell 是 cmd"。
    # AUTO 在 Windows 上就是 cmd，所以默认值仍需提示。
    if shell not in (ShellKind.AUTO, ShellKind.CMD):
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


def _shell_syntax_note(env: ShellEnvironment | None = None) -> str:
    """告诉模型"实际执行的是哪个 shell"，并给出三条有序的执行策略。

    不写这段的代价是实测出来的：模型按 bash 习惯写
    `curl ... ; echo `exit=$?``，而 Windows 上调的是 `%COMSPEC%`（cmd.exe），
    它**不把 `;` 当命令分隔符，而是当参数分隔符**——于是 curl 收到 `;`、`echo`、
    `` `exit=$?` `` 三个"额外 URL"，`-w` 对每个 URL 各打印一次，输出变成八行噪音、
    退出码 3（URL 格式错）；`head -20;` 则收到带分号的畸形参数，报
    `invalid trailing option`。

    两次失败都被读成了"networking 有问题"，而真实原因是"换了 shell 却没换语法"。
    所以这里必须把差异写在工具描述里——模型看不到我们用的是 cmd。

    审计 §12 后新增两件事：一是从**运行时探测**取实际 shell（不再靠 `os.name` 猜）；
    二是把执行策略排成"原生工具 → exec_argv → shell"，让模型在不需要 shell 语法时
    根本不进这条最容易出错的路径。
    """
    env = env or detect_shell_environment()
    strategy = (
        "执行优先级：文件工具 > exec_argv（固定程序传参数数组）> shell（仅管道/重定向/通配/变量）。"
    )
    names = ", ".join(env.available_names)
    if env.default is not ShellKind.CMD:
        return (
            f"本机 shell 是 {env.default_path}（POSIX）：用 ; 串联、$? 取退出码、反引号做替换。"
            f"可用解释器：{names}。需要别的语法可传 shell='bash'。\n" + strategy
        )
    return (
        f"本机 shell 是 {env.default_path}（cmd.exe，不是 bash）：串联用 & 或 &&，不要用 ;；"
        "退出码用 %errorlevel%，不是 $?；反引号不做替换。"
        f"可用解释器：{names}。需要 bash/POSIX 语法传 shell='bash'（argv 直启，不套 cmd）。\n"
        + strategy
    )


def build_shell_tools(
    execution: LocalExecution,
    jobs: ExecRegistry | None = None,
    shell_env: ShellEnvironment | None = None,
    *,
    sandbox_mode: str = "off",
) -> list[ToolDefinition]:
    """装配 `shell` / `exec_argv` / `shell_output` / `shell_kill`。

    四件共用**同一个** `ExecRegistry`。分成多次 `build_*` 调用再各自 new 一个注册表，
    会让 `shell_output` 永远找不到 `shell` / `exec_argv` 开的句柄，而现象是
    "模型说这个 job 不存在"。

    `shell_env` 可注入以便测试固定环境；不传就现场探测一次。工具描述据此动态生成，
    不再用 `os.name` 猜 shell 方言。

    `sandbox_mode` 决定哪些调用走进程级沙箱（仅 Windows 实现，非 Windows fail-closed）：
    `off` 永不沙箱；`always` 始终沙箱；`subagent` 只在子代理里沙箱（看本回合服务袋的
    `is_subagent` 标记）。**未知值按开启沙箱处理（fail-closed）**：配置写错不能静默
    把子代理命令降级成裸跑。
    """
    registry = jobs or ExecRegistry()
    env = shell_env or detect_shell_environment()
    normalized_mode = sandbox_mode.strip().lower() if isinstance(sandbox_mode, str) else ""

    def _sandbox_for(ctx: ToolContext) -> bool:
        if ctx.services.get("scheduled_prompt"):
            # 人工确认也不能扩大执行环境；不支持进程隔离时让原执行器拒绝。
            return True
        if normalized_mode == "off":
            return False
        if normalized_mode == "always":
            return True
        if normalized_mode == "subagent":
            return bool(ctx.services.get("is_subagent"))
        # 未知模式：保守按"开启沙箱"（fail-closed），绝不裸跑。
        return True

    async def _finish(
        handle: ExecHandle,
        *,
        timeout_s: float,
        cancel: CancelToken | None,
        scheduled: bool = False,
        hint_builder: Callable[[ExecResult], list[str]] | None = None,
    ) -> ToolOutcome:
        """两种启动方式共用的"等待 → 前台结果 / 转后台"生命周期。

        `hint_builder` 只在前台结束时调用：语法提示依赖本次的退出码与输出，
        后台快照阶段没有意义。这样 shell 与 exec_argv 不必各复制一份生命周期。
        """
        try:
            finished = await handle.wait(timeout_s=timeout_s, cancel=cancel)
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
            if hint_builder is not None:
                chunks.extend(hint_builder(result))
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

        if scheduled:
            # 单次审批不授予跨轮后台驻留权，不能留下无人看管的 job。
            await handle.close()
            return ToolOutcome(
                content="定时命令超时，已终止；请核实是否有部分变更。",
                is_error=True,
                code=str(ErrorCode.TOOL_BLOCKED),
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
            f"[未结束] {timeout_s:g}s 内没有退出，已转入后台，进程仍在运行。",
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

    async def shell(ctx: ToolContext, args: ShellArgs) -> ToolOutcome:
        # AUTO -> 原样走 %COMSPEC% / /bin/sh，老调用逐字兼容。
        # 显式解释器 -> argv 直接启动，不经过 cmd 这一层。
        argv: list[str] | None = None
        if args.shell is not ShellKind.AUTO:
            try:
                argv = shell_argv(args.shell, env, args.command)
            except ExecError as exc:
                return ToolOutcome(
                    content=str(exc),
                    is_error=True,
                    code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
                )
        sandbox = _sandbox_for(ctx)
        handle = (
            await execution.start_argv(argv, cwd=args.cwd, sandbox=sandbox)
            if argv is not None
            else await execution.start(args.command, cwd=args.cwd, sandbox=sandbox)
        )
        effective = args.shell if args.shell is not ShellKind.AUTO else env.default
        return await _finish(
            handle,
            timeout_s=args.timeout_s,
            cancel=ctx.cancel,
            scheduled=bool(ctx.services.get("scheduled_prompt")),
            hint_builder=lambda r: _syntax_hint(r, args.command, effective),
        )

    async def exec_argv(ctx: ToolContext, args: ExecArgvArgs) -> ToolOutcome:
        handle = await execution.start_argv(args.argv, cwd=args.cwd, sandbox=_sandbox_for(ctx))
        return await _finish(
            handle,
            timeout_s=args.timeout_s,
            cancel=ctx.cancel,
            scheduled=bool(ctx.services.get("scheduled_prompt")),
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
                "执行非交互式 shell 命令，返回 stdout/stderr/退出码。无 TTY，禁用 vim/top 等交互命令。\n"
                "timeout_s 内结束直接返回；未结束转后台并返回 job_id，用 shell_output 读、shell_kill 终止。"
                "慢命令建议 timeout_s=30 直接转后台。\n"
                "cwd 限工作区内；工作区外绝对路径写进命令。\n" + _shell_syntax_note(env)
            ),
            args_model=ShellArgs,
            handler=shell,
            danger=DangerLevel.EXEC,
            # 工具自己用 args.timeout_s 让步，executor 不再设外层超时——
            # 两层超时数值相近时必然冲突，而冲突的结果是"命令被外层掐死但句柄还活着"。
            timeout_s=None,
            world="computer",
            result_policy=ResultPolicy.LOG,
        ),
        ToolDefinition(
            name="exec_argv",
            priority=8,
            category="shell",
            # 按需发现：shell 常驻覆盖基础执行，argv 变体按需加载。
            always_visible=False,
            description=(
                "按 argv 数组直接启动程序，参数不经过任何 shell 解析"
                "（空格、中文、$、引号都是普通字符）；"
                "固定程序（git/python/java/node 等）优先用它，别拼命令字符串。\n"
                "timeout_s 内结束直接返回；否则转入后台并返回 job_id，"
                "用 shell_output/shell_kill 读输出或终止（与 shell 同一套句柄）。"
                "cwd 限工作区内；需要管道、重定向、通配符时改用 shell。"
            ),
            args_model=ExecArgvArgs,
            handler=exec_argv,
            danger=DangerLevel.EXEC,
            # 与 shell 同理：后台化由工具自己的 timeout_s 控制，外层不要再掐一次。
            timeout_s=None,
            world="computer",
            result_policy=ResultPolicy.LOG,
        ),
        ToolDefinition(
            name="shell_output",
            priority=9,
            category="shell",
            # 按需发现：后台任务需要读输出时由 tool_search/tool_load 加载。
            always_visible=False,
            description=(
                "读取后台命令（shell 或 exec_argv 启动的）的输出。"
                "传上一次返回的 next_stdout_offset / next_stderr_offset "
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
            result_policy=ResultPolicy.LOG,
        ),
        ToolDefinition(
            name="shell_kill",
            priority=10,
            category="shell",
            # 按需发现：终止后台命令的低频工具，按需加载。
            always_visible=False,
            description=(
                "终止一条后台命令（shell 或 exec_argv 启动的）的整个进程树（含子进程），"
                "并返回最后的输出片段。确认这条命令不需要了再用。"
            ),
            args_model=ShellKillArgs,
            handler=shell_kill,
            danger=DangerLevel.EXEC,
            world="computer",
        ),
    ]


__all__ = [
    "ExecArgvArgs",
    "ShellArgs",
    "ShellKillArgs",
    "ShellOutputArgs",
    "build_shell_tools",
]
