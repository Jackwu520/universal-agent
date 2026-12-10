"""上下文装配：把 session 事实裁剪成一次请求能放下的消息列表。

裁剪不是"删几条旧消息"，必须遵守两条硬规则，否则请求会直接 400：

1. **assistant(tool_calls) 与它的 tool 结果是一个整体。** 只丢 tool 结果会让 provider
   收到"引用了不存在的 tool_call_id"；只丢 assistant 会让 tool 结果变成孤儿。两者只能同生共死。
2. **不能丢掉最后一条 user 消息。** 那是本轮的任务。丢掉之后模型会开始自由发挥，
   而日志里看不出任何异常——这是最难查的一类 bug。

所以裁剪单位是"消息组"，不是"消息"。被裁掉的部分在 system prompt 里留一行说明，
让模型知道自己看到的不是全部历史，而不是以为自己记忆力出了问题。

图片另有一条规则（见 `KEEP_IMAGES`）：它比文字贵得多，而且会话里真正用得上的
只有最近几张，所以**先按张数收窄，再按字符预算裁剪**。
"""

from __future__ import annotations

from collections.abc import Sequence

from universal_agent.core.llm.types import (
    AssistantMessage,
    ImageBlock,
    Message,
    SystemMessage,
    TextBlock,
    ToolResultMessage,
)

# 一张图在请求里折算成多少字符。长边 1600 的 JPEG 约 110KB，本地 9B 模型看一张图
# 要花上千个视觉 token。原先图片记 0 字符，等于告诉预算"图片不要钱"：
# 每次观察都带图之后，图是会话里长得最快的东西，而预算对此毫无察觉。
IMAGE_CHARS = 8_000
# 一次请求里最多保留几张图。模型真正用得上的只有最近这几张（当前屏幕、上一步没成功时
# 的"动作后的屏幕"）；更早的画面既贵又不再指导下一步。
KEEP_IMAGES = 2
_IMAGE_PLACEHOLDER = "（更早的截图已省略：请求里只保留最近两张画面）"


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


def count_images(message: Message) -> int:
    return sum(1 for block in message.content if isinstance(block, ImageBlock))


def keep_last_images(message: Message, keep: int) -> Message:
    """只保留这条消息里**最后** `keep` 张图，其余换成一句文字占位；返回**副本**。

    原消息是会话日志里的对象，不能改：改了它，回放时人会以为模型当时没收到过图。
    """
    images = count_images(message)
    if images <= max(keep, 0):
        return message
    spare = images - max(keep, 0)
    # 类型标成 list[object]：五种消息的 content 元素类型各不相同，而 model_copy 不做校验，
    # 这里只需要保证"非图片块原样保留、图片块换成 TextBlock"。
    blocks: list[object] = []
    after_placeholder = False
    for block in message.content:
        if spare > 0 and isinstance(block, ImageBlock):
            spare -= 1
            # 相邻的几张图换成同一句占位，不必一张一句。
            if not after_placeholder:
                blocks.append(TextBlock(text=_IMAGE_PLACEHOLDER))
            after_placeholder = True
        else:
            blocks.append(block)
            after_placeholder = False
    return message.model_copy(update={"content": blocks})


def estimate_chars(messages: Sequence[Message]) -> int:
    total = 0
    for message in messages:
        total += 24  # 角色/结构的固定开销，低估会让长会话反复超限
        total += len(message.text)
        total += IMAGE_CHARS * count_images(message)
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
        # 图从最新的往前数，留满 `KEEP_IMAGES` 张为止。必须排在预算计算**之前**：
        # 先裁剪再收窄，会让已经被占位替换的图还占着预算，多裁掉几组本来放得下的消息。
        remaining = KEEP_IMAGES
        for unit in reversed(units):
            for position in range(len(unit) - 1, -1, -1):
                images = count_images(unit[position])
                unit[position] = keep_last_images(unit[position], remaining)
                remaining = max(0, remaining - images)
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
