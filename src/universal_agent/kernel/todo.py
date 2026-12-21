"""待办清单的数据契约。

为什么放在 kernel 而不是 tools / session：三边都要用它，放任何一侧都会逼出反向依赖。

- `tools` 用它做参数校验与回显（todos 是工具入参）；
- `session` 用它做事件载荷（`todo/update` 要能强校验）；
- 前端用它渲染（字段名就是协议）。

三态而不是 `done: bool`：`in_progress` 是模型最需要的外部记忆——"我刚做到第 3 步"这件事
靠 token 记不住，靠一个显式状态位能。也正因为有它，UI 才能显示"正在做哪一项"，
而不是只知道"一共几项、完成几项"。
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field


class TodoStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"


class TodoItem(BaseModel):
    content: str = Field(min_length=1, max_length=200)
    status: TodoStatus = TodoStatus.PENDING


def summarize(items: list[TodoItem]) -> dict[str, int]:
    """按状态计数。空列表也返回三个 0，避免调用方到处写 `or 0`。"""
    counts = {status.value: 0 for status in TodoStatus}
    for item in items:
        counts[item.status.value] += 1
    return counts


__all__ = ["TodoItem", "TodoStatus", "summarize"]
