"""上下文装配：把 session 事实裁剪成一次请求能放下的消息列表。

裁剪不是"删几条旧消息"，必须遵守两条硬规则，否则请求会直接 400：

1. **assistant(tool_calls) 与它的 tool 结果是一个整体。** 只丢 tool 结果会让 provider
   收到"引用了不存在的 tool_call_id"；只丢 assistant 会让 tool 结果变成孤儿。两者只能同生共死。
2. **不能丢掉最后一条 user 消息。** 那是本轮的任务。丢掉之后模型会开始自由发挥，
   而日志里看不出任何异常——这是最难查的一类 bug。

所以裁剪单位是"消息组"，不是"消息"。被裁掉的部分在 system prompt 里留一行说明，
让模型知道自己看到的不是全部历史，而不是以为自己记忆力出了问题。
"""

from __future__ import annotations

from collections.abc import Sequence

from universal_agent.llm.types import (
    AssistantMessage,
    Message,
    SystemMessage,
    TextBlock,
    ToolResultMessage,
)


def group_units(messages: Sequence[Message]) -> list[list[Message]]:
    units: list[list[Message]] = []
    for message in messages:
        if isinstance(message, ToolResultMessage) and units and is_tool_call_message(units[-1][0]):
            units[-1].append(message)
            continue
        units.append([message])
    return units


def is_tool_call_message(message: Message) -> bool:
    """带工具调用的 assistant 消息。它与紧随其后的 tool 结果必须同进同退，
    裁剪与压缩都靠这个判断划分不可分割的组。"""
    return isinstance(message, AssistantMessage) and bool(message.tool_calls)


def estimate_chars(messages: Sequence[Message]) -> int:
    total = 0
    for message in messages:
        total += 24  # 角色/结构的固定开销，低估会让长会话反复超限
        total += len(message.text)
        if isinstance(message, AssistantMessage):
            for call in message.tool_calls:
                total += len(call.name) + len(str(call.arguments))
    return total


class ContextBuilder:
    def __init__(self, *, max_chars: int = 160_000, min_units: int = 2) -> None:
        self._max_chars = max_chars
        self._min_units = min_units

    @property
    def max_chars(self) -> int:
        return self._max_chars

    def build(self, system: SystemMessage, surface: Sequence[Message]) -> list[Message]:
        units = group_units(surface)
        budget = self._max_chars - estimate_chars([system])
        total = sum(estimate_chars(unit) for unit in units)
        dropped = 0
        while total > budget and len(units) > self._min_units:
            removed = units.pop(0)
            total -= estimate_chars(removed)
            dropped += 1

        if dropped == 0:
            return [system, *(m for unit in units for m in unit)]

        note = (
            f"\n\n[上下文预算：更早的 {dropped} 组消息已省略。"
            "如需其中的细节，请用工具重新读取，而不是凭印象复述。]"
        )
        trimmed_system = SystemMessage(
            content=[*system.content, TextBlock(text=note)]
        )
        return [trimmed_system, *(m for unit in units for m in unit)]
