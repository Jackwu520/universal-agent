"""Inbox：用户输入的收件箱，也是"人在环里插话"的唯一入口。

为什么不是直接 `log.user_message(text)`：Agent 正在跑一个 20 步的 turn 时，用户可能
在中途补充一句"顺便把测试也跑了"。有两种处理方式，语义完全不同：

- **next-turn**：等这一轮跑完再处理。安全，但用户会觉得"我说了它没反应"。
- **next-step**：下一个 step 之前插进上下文。响应快，但会打断模型当前的计划。

把两者做成两条队列而不是一个布尔开关，是因为它们的**正确时机不同**：工具执行到一半时
插话，模型会在"已经改了 3 个文件"的状态上继续决策，这是用户想要的；而在 LLM 流式输出
中途插话，只会让当前这次生成白费。所以：step 边界消费 next-step，turn 边界消费 next-turn。
"""

from __future__ import annotations

import secrets
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum


class InboxKind(StrEnum):
    NEXT_TURN = "next_turn"
    NEXT_STEP = "next_step"


@dataclass(frozen=True, slots=True)
class InboxItem:
    id: str
    text: str
    kind: InboxKind
    source: str = "user"
    created: datetime = field(default_factory=lambda: datetime.now(UTC))


class SteeringInbox:
    def __init__(self) -> None:
        self._turn: deque[InboxItem] = deque()
        self._step: deque[InboxItem] = deque()

    def push(
        self, text: str, *, kind: InboxKind = InboxKind.NEXT_TURN, source: str = "user"
    ) -> InboxItem:
        item = InboxItem(
            id=f"in_{secrets.token_hex(4)}", text=text, kind=kind, source=source
        )
        (self._step if kind is InboxKind.NEXT_STEP else self._turn).append(item)
        return item

    def claim_turn(self) -> list[InboxItem]:
        return self._drain(self._turn)

    def claim_step(self) -> list[InboxItem]:
        return self._drain(self._step)

    def return_items(self, items: list[InboxItem]) -> None:
        """把未消费的输入放回队首（保持原顺序）。

        只有一种真实场景：claim 之后写 session 日志失败。此时用户的话还没成为事实，
        丢掉等于静默吞掉用户输入——那是比崩溃更糟的失败方式。
        """
        for item in reversed(items):
            target = self._step if item.kind is InboxKind.NEXT_STEP else self._turn
            target.appendleft(item)

    def pending(self, kind: InboxKind | None = None) -> int:
        if kind is InboxKind.NEXT_TURN:
            return len(self._turn)
        if kind is InboxKind.NEXT_STEP:
            return len(self._step)
        return len(self._turn) + len(self._step)

    def peek(self, kind: InboxKind = InboxKind.NEXT_TURN) -> str | None:
        queue = self._step if kind is InboxKind.NEXT_STEP else self._turn
        return queue[0].text if queue else None

    def empty(self) -> bool:
        return not self._turn and not self._step

    @staticmethod
    def _drain(queue: deque[InboxItem]) -> list[InboxItem]:
        items = list(queue)
        queue.clear()
        return items
