"""子进程的创建与终止。

只有两个函数，因为它们各有**一个平台分支**，而这个分支是全仓库最容易写错的地方：

- `spawn()`：Windows 要 `CREATE_NEW_PROCESS_GROUP`，POSIX 要 `start_new_session`；
  少一个，取消时就只能杀直接子进程，`sh -c "npm test"` 的孙进程会变成孤儿继续跑。
- `terminate()`：Windows 没有进程组信号，`taskkill /T` 是唯一可靠的整树终止；
  POSIX 用 `killpg`。

放在单独文件里是为了让 `local.py`（一次性 run）与 `handles.py`（可观察的句柄）
共用同一份实现——两份 `taskkill` 参数迟早会漂移。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from universal_agent.tool.execution import sandbox

# Windows: CREATE_NEW_PROCESS_GROUP。取消时能整组杀掉，而不是留下孙进程。
_CREATE_NEW_PROCESS_GROUP = 0x00000200
# Windows: CREATE_NO_WINDOW。非交互式命令不弹黑色控制台（沙箱分支另走 sandbox.py，
# 低完整性进程加这个标志会 0xC0000142，故不共用）。
_CREATE_NO_WINDOW = 0x08000000
_CREATE_FLAGS = _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW


async def spawn(
    command: str, workdir: Path, *, sandbox_workspace: Path | None = None
) -> asyncio.subprocess.Process:
    """起一个非交互式 shell 进程。

    `create_subprocess_shell` 而不是 exec + argv 拆分：模型给的是完整的命令行，
    我们明确**不做**命令解析：白名单永远漏，真正的防线是审批与工作区监狱。

    `sandbox_workspace` 不为 None 时改走进程级沙箱（`sandbox.spawn_sandboxed`）：
    命令被限制为只能写该工作区，且初始化失败/非 Windows 时抛 `SandboxSetupError`
    而不是裸跑（fail-closed）；为 None 时是原来的普通进程行为。
    """
    if sandbox_workspace is not None:
        sandbox.preflight_sandbox(sandbox_workspace)
        return await sandbox.spawn_sandboxed(
            sandbox.shell_cmdline(command), workdir, sandbox_workspace
        )
    if os.name == "nt":
        return await asyncio.create_subprocess_shell(
            command,
            cwd=str(workdir),
            # 显式给 NUL。`stdin=None` 会让子进程**继承本进程的标准输入**，而窗口化的
            # 桌面进程根本没有可用的标准输入——那是一条没有意义、只可能出错的继承。
            # 桌面版里所有命令都是非交互的，给 NUL 才是它们真实的处境。
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=_CREATE_FLAGS,
        )
    return await asyncio.create_subprocess_shell(
        command,
        cwd=str(workdir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )


async def spawn_argv(
    argv: list[str], workdir: Path, *, sandbox_workspace: Path | None = None
) -> asyncio.subprocess.Process:
    """按结构化参数启动一个程序，完全不经过 shell 解析。

    与 `spawn()` 共用同一套进程组设置，所以取消、整树终止、输出管道的行为
    完全一致；区别只在**参数如何到达程序**：这里是一个 argv 数组，空格、中文、
    `$`、`"` 都是普通字符，不再被任何一层 cmd/bash 重新解释。

    Git / Python / java 这类固定程序都应走这里。空 argv 直接拒绝——
    `create_subprocess_exec()` 会给一个很难懂的 `IndexError`。

    `sandbox_workspace` 与 `spawn()` 同义：走沙箱 runner，命令行由
    `sandbox.argv_cmdline(argv)` 生成（`list2cmdline` 口径，保持每个参数一个 token）。
    """
    if not argv:
        raise ValueError("argv must contain at least the program name")
    if sandbox_workspace is not None:
        sandbox.preflight_sandbox(sandbox_workspace)
        return await sandbox.spawn_sandboxed(sandbox.argv_cmdline(argv), workdir, sandbox_workspace)
    if os.name == "nt":
        return await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(workdir),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=_CREATE_FLAGS,
        )
    return await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(workdir),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )


async def terminate(proc: asyncio.subprocess.Process) -> None:
    """终止整个进程树，并等它真的退出。

    幂等：进程已经退出时直接返回。调用方不需要先判断 returncode。
    """
    if proc.returncode is not None:
        return
    if os.name == "nt":
        killer = await asyncio.create_subprocess_exec(
            "taskkill",
            "/F",
            "/T",
            "/PID",
            str(proc.pid),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            # taskkill 是控制台程序：窗口化的桌面进程（pythonw）起它不隐藏就会闪一下黑框。
            creationflags=_CREATE_NO_WINDOW,
        )
        await killer.wait()
    else:
        killpg = getattr(os, "killpg", None)
        getpgid = getattr(os, "getpgid", None)
        if killpg is None or getpgid is None:  # pragma: no cover - 非 POSIX 平台
            proc.kill()
        else:
            try:
                killpg(getpgid(proc.pid), 9)
            except (ProcessLookupError, PermissionError):  # pragma: no cover - 已退出
                proc.kill()
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except TimeoutError:  # pragma: no cover - 极端情况
        proc.kill()


__all__ = ["spawn", "spawn_argv", "terminate"]
