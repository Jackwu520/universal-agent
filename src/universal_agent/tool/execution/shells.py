"""Shell 环境探测与解释器解析。

审计 §12 的 R2：默认 shell 由 `%COMSPEC%` 隐式决定，模型只从静态描述里读到
"cmd.exe"，既不知道本机实际用哪个解释器，也不知道还有哪些可用。这个文件是
**唯一的事实来源**：工具描述与 prompt 环境节都从这里取，避免两处各说各话。

三个刻意的设计：

1. **探测的是"实际会被 spawn 用到的 shell"，不是用户偏好的 shell。** POSIX 上
   `create_subprocess_shell` 固定用 `/bin/sh`，即使 `$SHELL` 是 zsh 也不能报 zsh——
   报了模型就会按 zsh 语法写，而真正执行的是 sh。
2. **只探测、不启动进程。** `shutil.which` 几次 stat，足够便宜，可以在每次 prompt
   装配时调用；健康度自检（M5）留给以后，这里不碰 PATH 上的 java/git 是否可用。
3. **显式解释器走 argv，不走字符串。** `shell_argv()` 返回的列表直接交给
   `create_subprocess_exec`，于是 `"bash -c 'echo $d'"` 不再被 cmd 吃掉一层反斜杠。
   CMD 是唯一的例外：Windows 上默认 shell 就是它，走原来的 `create_subprocess_shell`
   已经是单层的，反而没有 `/c` + 引号的歧义。
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from universal_agent.kernel.errors import ErrorCode
from universal_agent.tool.execution.local import ExecError


class ShellKind(StrEnum):
    """工具参数里可显式指定的解释器。

    `AUTO` 保留旧语义（`%COMSPEC%` / `/bin/sh`），因此老调用完全兼容。
    """

    AUTO = "auto"
    CMD = "cmd"
    POWERSHELL = "powershell"
    BASH = "bash"
    SH = "sh"


@dataclass(frozen=True, slots=True)
class ShellEnvironment:
    """一次探测的快照。不可变，工具描述与 prompt 可以各取一份而不互相污染。"""

    default: ShellKind
    default_path: str
    # 只放**确认可用**的解释器；`resolve` 查不到时返回 None。
    executables: dict[ShellKind, str]

    def resolve(self, kind: ShellKind) -> str | None:
        return self.executables.get(kind)

    @property
    def available_names(self) -> tuple[str, ...]:
        return tuple(sorted(k.value for k in self.executables))

    def describe(self) -> str:
        """给 prompt "运行环境" 节的一行事实。

        不写"推荐用什么"——那是工具描述的事；这里只陈述实际探测到的东西。
        """
        names = ", ".join(self.available_names) or "无"
        return f"Shell：默认 {self.default.value} ({self.default_path})；可用解释器：{names}。"


def detect_shell_environment() -> ShellEnvironment:
    """探测默认 shell 与可用解释器。不抛异常，探测不到就留空。"""
    executables: dict[ShellKind, str] = {}

    if os.name == "nt":
        # COMSPEC 就是 create_subprocess_shell 真正使用的解释器。
        comspec = os.environ.get("COMSPEC") or ""
        default_path = comspec or shutil.which("cmd.exe") or "cmd.exe"
        executables[ShellKind.CMD] = default_path
        default = ShellKind.CMD
    else:
        # POSIX 上 create_subprocess_shell 固定 /bin/sh，与 $SHELL 无关。
        default_path = shutil.which("sh") or "/bin/sh"
        executables[ShellKind.SH] = default_path
        default = ShellKind.SH

    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if powershell:
        executables[ShellKind.POWERSHELL] = powershell

    bash = shutil.which("bash")
    if bash:
        executables[ShellKind.BASH] = bash

    return ShellEnvironment(default=default, default_path=default_path, executables=executables)


def shell_argv(kind: ShellKind, env: ShellEnvironment, command: str) -> list[str] | None:
    """把"解释器 + 命令字符串"变成可直接 `create_subprocess_exec` 的 argv。

    返回 `None` 表示"走默认 shell 的字符串路径"——仅用于 CMD：Windows 上默认
    就是 cmd，`create_subprocess_shell(command)` 已经是单层，包一层 `cmd /c`
    反而引入引号歧义。

    解释器不存在时抛 `ExecError`（带 `EXEC_PATH_ESCAPE` 之外的执行失败码），
    由工具层转成可读的工具结果，而不是让 Agent loop 崩掉。
    """
    if kind is ShellKind.AUTO:
        return None

    resolved = env.resolve(kind)
    if resolved is None:
        raise ExecError(
            f"shell interpreter {kind.value!r} is not available; "
            f"available: {', '.join(env.available_names) or 'none'}",
            code=ErrorCode.EXEC_FAILED,
        )

    if kind is ShellKind.CMD:
        return None
    if kind is ShellKind.POWERSHELL:
        return [resolved, "-NoProfile", "-NonInteractive", "-Command", command]
    if kind is ShellKind.BASH and os.name == "nt":
        system_root = os.environ.get("SystemRoot")
        if system_root:
            system_dir = Path(system_root) / "System32"
            wsl = system_dir / "wsl.exe"
            if Path(resolved) == system_dir / "bash.exe" and wsl.is_file():
                # 旧 WSL 启动器会先经一层登录 shell 展开命令中的变量。直接运行 distro
                # 内的 Bash，使整条命令只被解释一次。Git Bash 仍走普通 argv。
                return [str(wsl), "--exec", "/bin/bash", "-c", command]
    # bash / sh：刻意不加 -l，避免加载 profile 打出一堆与命令无关的噪音
    # （`/etc/msystem: line 26 ...` 那类）。
    return [resolved, "-c", command]


__all__ = [
    "ShellEnvironment",
    "ShellKind",
    "detect_shell_environment",
    "shell_argv",
]
