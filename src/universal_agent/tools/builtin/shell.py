"""Shell 工具：唯一的 EXEC 级内置能力。

刻意**不**做命令白名单——白名单永远漏，真正的防线是 Permission（mode=ask 时每条命令都要确认）
与工作区监狱。工具的描述里明确告诉模型"没有交互式终端"，否则它会写出 `vim`、`top`、
`git rebase -i` 这类需要 TTY 的命令，然后卡到超时。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from universal_agent.execution.local import LocalExecution
from universal_agent.kernel.errors import ErrorCode
from universal_agent.policy.permission import DangerLevel
from universal_agent.tools.types import ToolContext, ToolDefinition, ToolOutcome


class ShellArgs(BaseModel):
    command: str = Field(description="要执行的 shell 命令，非交互式")
    cwd: str | None = Field(default=None, description="工作目录（相对工作区根），默认根目录")
    timeout_s: float = Field(default=120.0, ge=1, le=600, description="超时秒数")


def build_shell_tool(execution: LocalExecution) -> ToolDefinition:
    async def shell(ctx: ToolContext, args: ShellArgs) -> ToolOutcome:
        result = await execution.run(
            args.command,
            cwd=args.cwd,
            timeout_s=args.timeout_s,
            cancel=ctx.cancel,
        )
        chunks: list[str] = [f"exit_code: {result.exit_code} ({result.duration_ms} ms)"]
        if result.stdout.strip():
            chunks.append(f"stdout:\n{result.stdout.rstrip()}")
        if result.stderr.strip():
            chunks.append(f"stderr:\n{result.stderr.rstrip()}")
        if result.timed_out:
            chunks.append(f"[超时：超过 {args.timeout_s}s，进程树已终止]")
        if result.truncated:
            chunks.append("[输出已被截断]")
        return ToolOutcome(
            content="\n".join(chunks),
            is_error=result.timed_out or result.exit_code != 0,
            code=str(ErrorCode.TOOL_TIMEOUT) if result.timed_out else None,
            value={"exit_code": result.exit_code, "duration_ms": result.duration_ms},
        )

    return ToolDefinition(
        name="shell",
        description=(
            "执行非交互式 shell 命令并返回 stdout/stderr/退出码。"
            "没有 TTY：不要用 vim/top/需要交互输入的命令。长命令请设 timeout_s。"
        ),
        args_model=ShellArgs,
        handler=shell,
        danger=DangerLevel.EXEC,
        timeout_s=600.0,
    )
