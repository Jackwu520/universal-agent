"""`todo_write`：把计划变成会话状态。

为什么这是一个**工具**而不是 loop 内部的自动规划：

- 计划是模型的产物，不是框架的产物。框架替它拆步骤只会拆出一堆正确的废话；
- 只有模型自己写下来，下一 step 的它才看得见"我做到第几步"——上下文窗口里
  几十条工具结果之间，"当前进度"这个信息没有任何天然位置；
- 全量覆盖而不是增量：模型改一项状态时会重发整张表，因此日志里每一版都是自洽快照，
  重放时不需要回放一串 diff。

代价是 token：一次 5 项的计划大约 120 token。与"模型忘了自己在第几步然后重新开始"相比，
这笔钱很便宜。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from universal_agent.agent.kernel.types.todo import TodoItem, TodoStatus, summarize
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.security.policy.permission import DangerLevel

_MAX_ITEMS = 20

_MARK = {
    TodoStatus.PENDING: "[ ]",
    TodoStatus.IN_PROGRESS: "[>]",
    TodoStatus.COMPLETED: "[x]",
}


class TodoWriteArgs(BaseModel):
    todos: list[TodoItem] = Field(
        max_length=_MAX_ITEMS,
        description="完整的计划列表（不是增量）。修改某项状态时也要重发全部项。空列表表示清空计划。",
    )


def _render(items: list[TodoItem]) -> str:
    counts = summarize(items)
    if not items:
        return "计划已清空。"
    lines = [
        f"计划已更新：共 {len(items)} 项"
        f"（完成 {counts['completed']} / 进行中 {counts['in_progress']} / 待办 {counts['pending']}）"
    ]
    for index, item in enumerate(items, start=1):
        lines.append(f"{_MARK[item.status]} {index}. {item.content}")

    # "下一步"要显式指出，否则模型容易一边看着清单一边回头重做已完成项。
    next_item = next((i for i in items if i.status is not TodoStatus.COMPLETED), None)
    if next_item is None:
        lines.append("全部完成。")
    else:
        index = items.index(next_item) + 1
        lines.append(f"当前应推进第 {index} 项：{next_item.content}")
        # 多个进行中不是错误，但会让"现在做哪一项"失去意义，所以点名提醒。
        running = counts["in_progress"]
        if running > 1:
            lines.append(f"注意：{running} 项同时标记为进行中，同一时间只应有一项。")
    return "\n".join(lines)


def build_todo_tool() -> ToolDefinition:
    async def todo_write(ctx: ToolContext, args: TodoWriteArgs) -> ToolOutcome:
        items = list(args.todos)
        return ToolOutcome(
            content=_render(items),
            value={"todos": [item.model_dump(mode="json") for item in items]},
        )

    return ToolDefinition(
        name="todo_write",
        priority=11,
        category="plan",
        always_visible=True,
        description=(
            "维护本次任务的计划清单（会话内状态，不写文件）。"
            "任务需要 3 步以上、或用户给了多条要求时，先列计划；每完成一步就重发整张表更新状态。"
            "同一时间只保留一项 in_progress。一两步就能做完的琐事不要用。"
        ),
        args_model=TodoWriteArgs,
        handler=todo_write,
        # 只改会话内状态，不碰工作区与进程：只读档位下也允许——做只读分析同样需要列计划。
        danger=DangerLevel.READ,
        # 不做并发安全：同批次两条 todo_write 并行会互相覆盖，串行才能保证"最后一次是用户看到的那次"。
        concurrency_safe=False,
        timeout_s=10.0,
    )


__all__ = ["TodoWriteArgs", "build_todo_tool"]
