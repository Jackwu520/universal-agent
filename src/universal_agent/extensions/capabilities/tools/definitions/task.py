"""`task` 工具：把一段子任务交给独立的子代理，拿回它的结论。

为什么值得一个工具而不是"模型自己多调几次"：

- **上下文隔离**。一个"把 src 下所有模块的 import 关系梳理出来"的任务会读二十个文件，
  这些工具结果留在主对话里，就是二十条与主线无关的长文本——它们会一直占着预算，
  最后逼着压缩把真正重要的东西压掉。
- **可回看**。子代理有独立会话（`parent_session` 指向父会话），过程完整落盘。
  主对话只留一句结论，但"它到底怎么查的"随时能点进去看。
- **失败可归因**。子代理跑挂了不会污染父对话的历史，父只看到"未完成 + 原因"。

并行策略（受控，不是全局并发安全）：
- `readonly=true` 的子代理由装配层以 PermissionMode.READONLY 在**执行层**强制只读，
  注册表也裁到只读子集；它们可以在同一批次并行，并发数由 `subagent_max_parallel` 限制。
- `readonly=false`（写任务）保持串行：两个子代理同时改同一工作区会数据竞争，
  出问题后日志里看起来像"模型自己改错了文件"，几乎无法归因。
- 工具本身 `concurrency_safe=False`；并行资格由 `parallel_when`/`danger_when` 按参数细化，
  绝不把整个 task 标成并发安全。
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
    # 当前统一任务里的计划步骤 id。装配层用它把子会话/子任务绑定到对应 DAG 节点，
    # 完成后把结论写回该节点（声明态，不冒充核验通过）。None = 普通独立委派。
    step_id: str | None = None
    # 只读子代理：装配层用 PermissionMode.READONLY 在**执行层**强制它只能调用 READ 工具，
    # 并把注册表裁到只读子集。即便 prompt 让它写，写工具也会被执行器拒绝（fail-closed）。
    # 只读子代理可并行（受全局并发上限约束）；写子代理一律串行。
    readonly: bool = False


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
    readonly: bool = Field(
        default=False,
        description=(
            "只读子代理：只能读文件/搜索/查询，不能写文件或执行命令（由执行层强制）。"
            "调查、梳理、资料分析类任务用 true——这类子代理可并行，快且不会改坏工作区。"
            "需要改文件的实现任务用 false（默认），会串行执行。"
        ),
    )
    step_id: str | None = Field(
        default=None,
        description=(
            "当前统一任务中的计划步骤 id（可选）。DAG 节点委派给子代理时传它，"
            "完成后结论会写回该节点；不传则只作为独立子会话/子任务。"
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
            readonly=args.readonly,
            step_id=args.step_id,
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
                "readonly": args.readonly,
            },
        )

    return ToolDefinition(
        name="task",
        # 前移到 shell 之前：让模型在"自己扫一堆文件"之前先看到委派选项。
        priority=8,
        category="delegation",
        # 按需发现：子代理委派是低频高级能力，tool_search 索引，模型判断需要时加载。
        always_visible=False,
        description=(
            "把可独立完成、会产生大量中间输出的子任务交给子代理，只拿回结论。"
            "【适合委派】跨多个文件/模块的调查梳理、独立资料分析、需要读很多文件再归纳的事——"
            "这类任务用 readonly=true，只读子代理可并行，快且不碰工作区。"
            "【不适合】需要和用户来回确认的事、一两次工具调用就能完成的琐事——直接自己做，别委派。"
            "【用法】同时在一条消息里发多个 readonly=true 的 task 就会并行（上限由配置控制）；"
            "要改文件的实现任务用 readonly=false，会串行执行。子代理看不到当前对话，prompt 必须自包含。"
            "判定要委派后，第一条动作就发 task，不要先自己列目录/搜索；探索交给子代理。"
            "DAG 节点委派时传 step_id，完成后结论写回该节点（仍不等于核验通过）。"
            "子代理继承当前权限档位，它内部的写操作仍会按档位审批。"
        ),
        args_model=TaskArgs,
        handler=task,
        danger=DangerLevel.EXEC,
        # 整体仍非并发安全（写任务串行）——只在 readonly=true 时按参数放行并行。
        concurrency_safe=False,
        parallel_when=lambda arguments: arguments.get("readonly") is True,
        # 只读子代理的"派发"动作本身不写任何东西，按 READ 对待（ASK 模式自动放行、可并行）；
        # 子代理内部的任何写仍由它自己的执行器以 READONLY 档位拦截。
        danger_when=lambda arguments: (
            DangerLevel.READ if arguments.get("readonly") is True else DangerLevel.EXEC
        ),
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
