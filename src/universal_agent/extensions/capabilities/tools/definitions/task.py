"""`task` 工具：把一段子任务交给独立的子代理，拿回它的结论。

为什么值得一个工具而不是"模型自己多调几次"：

- **上下文隔离**。一个"把 src 下所有模块的 import 关系梳理出来"的任务会读二十个文件，
  这些工具结果留在主对话里，就是二十条与主线无关的长文本——它们会一直占着预算，
  最后逼着压缩把真正重要的东西压掉。
- **可回看**。子代理有独立会话（`parent_session` 指向父会话），过程完整落盘。
  主对话只留一句结论，但"它到底怎么查的"随时能点进去看。
- **失败可归因**。子代理跑挂了不会污染父对话的历史，父只看到"未完成 + 原因"。

刻意不做的事：不做并行（`concurrency_safe=False`）。两个子代理同时改同一个工作区，
出问题后日志里看起来像"模型自己改错了文件"，几乎无法归因。慢一点是可接受代价。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from pydantic import BaseModel, Field

from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.cancel import CancelToken
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.security.policy.permission import DangerLevel

# 回给父代理的文本上限。子代理的完整结论在它的会话里，主对话只需要结论，
# 不需要它走过的每一步——留太长会把父代理的上下文又撑起来，白做了隔离。
_REPLY_CLIP = 3_000


@dataclass(frozen=True, slots=True)
class SubagentRequest:
    prompt: str
    title: str
    parent_session: str
    turn: int
    # glob 列表，如 ("home_*",)。None = 继承父代理的全部工具。
    # 工具只负责原样传下去，裁剪发生在装配层——因为"哪些工具存在"只有那一层知道。
    capabilities: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class SubagentResult:
    session_id: str
    text: str
    reason: str
    steps: int
    error: str | None = None


# `run` 由装配层实现（`product.runtime`），工具不关心子代理是怎么造出来的。
SubagentSpawner = Callable[[SubagentRequest, CancelToken | None], Awaitable[SubagentResult]]


class TaskArgs(BaseModel):
    description: str = Field(
        min_length=2,
        max_length=40,
        description="3–6 个字的任务标题，会成为子会话的名字，用于事后回看",
    )
    prompt: str = Field(
        min_length=1,
        description=(
            "交给子代理的完整任务描述。它看不到当前对话，所以背景、目标、"
            "验收标准都要写进来；不要写「参考上面的内容」。"
        ),
    )
    capabilities: list[str] | None = Field(
        default=None,
        description=(
            '只把这些工具交给子代理（glob，如 ["home_*"]）。不填则继承当前 Agent 的工具集。'
            "子代理不会得到比你更多的工具。"
        ),
    )


def _clip(text: str, limit: int = _REPLY_CLIP) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…（已截断，完整结论在上面的子会话里）"


def _render(result: SubagentResult) -> str:
    head = f"子代理{'完成' if result.reason == 'completed' else '未完成'}（会话 {result.session_id}，{result.steps} 步，reason={result.reason}）"
    if result.error:
        head += f"\n失败原因：{result.error}"
    body = _clip(result.text) if result.text.strip() else "（子代理没有输出文本结论）"
    return f"{head}\n\n{body}"


def build_task_tool() -> ToolDefinition:
    async def task(ctx: ToolContext, args: TaskArgs) -> ToolOutcome:
        spawner = ctx.services.get("subagent")
        if not callable(spawner):
            return ToolOutcome(
                content=(
                    "subagent is not available here: a subagent cannot spawn another subagent, "
                    "and headless runs may not provide the spawner"
                ),
                is_error=True,
                code=str(ErrorCode.TOOL_BLOCKED),
            )
        request = SubagentRequest(
            prompt=args.prompt,
            title=args.description,
            parent_session=ctx.session_id,
            turn=ctx.turn,
            capabilities=tuple(args.capabilities) if args.capabilities else None,
        )
        result = await spawner(request, ctx.cancel)
        return ToolOutcome(
            content=_render(result),
            is_error=result.reason not in ("completed", "aborted"),
            code=None if result.reason in ("completed", "aborted") else str(ErrorCode.TOOL_FAILED),
            value={
                "session_id": result.session_id,
                "reason": result.reason,
                "steps": result.steps,
            },
        )

    return ToolDefinition(
        name="task",
        priority=14,
        category="delegation",
        always_visible=True,
        description=(
            "把一个可以独立完成、且会产生大量中间输出的子任务交给子代理，只拿回结论。"
            "适合：跨多个文件的调查/梳理、独立的实现任务。不适合：需要和用户来回确认的事、"
            "一两次工具调用就能完成的琐事。子代理看不到当前对话，prompt 必须自包含。"
            "子代理继承当前权限档位，它内部的写操作仍会按档位审批。"
        ),
        args_model=TaskArgs,
        handler=task,
        danger=DangerLevel.EXEC,
        concurrency_safe=False,
        # 子代理要跑完自己的 turn（最多 max_steps 个 step），比普通工具长得多。
        timeout_s=1_800.0,
    )


__all__ = [
    "SubagentRequest",
    "SubagentResult",
    "SubagentSpawner",
    "TaskArgs",
    "build_task_tool",
]
