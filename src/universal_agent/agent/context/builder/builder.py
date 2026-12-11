"""上下文装配：把 session 事实裁剪成一次请求能放下的消息列表。

裁剪不是"删几条旧消息"，必须遵守两条硬规则，否则请求会直接 400：

1. **assistant(tool_calls) 与它的 tool 结果是一个整体。** 只丢 tool 结果会让 provider
   收到"引用了不存在的 tool_call_id"；只丢 assistant 会让 tool 结果变成孤儿。两者只能同生共死。
2. **不能丢掉最后一条 user 消息。** 那是本轮的任务。丢掉之后模型会开始自由发挥，
   而日志里看不出任何异常——这是最难查的一类 bug。

所以裁剪单位是"消息组"，不是"消息"。被裁掉的部分由**会话日志**写成一条
`context/trimmed` 事件（一句"更早的 N 组已省略" + 它遮蔽的 seq 区间），
而不是装配时偷偷丢掉再往 system 里补一句话——后者会让"模型看到的历史"
和"日志里的历史"分叉，而分叉之后没有任何东西能解释模型为什么"忘了"。

图片另有一条规则（见 `KEEP_IMAGES`）：它比文字贵得多，而且会话里真正用得上的
只有最近几张，所以**先按张数收窄，再按字符预算裁剪**。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    ImageBlock,
    Message,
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


def group_node_units(
    nodes: Sequence[tuple[int, Message]],
) -> list[list[tuple[int, Message]]]:
    """同 `group_units`，但保留每个节点在日志里的 seq。

    seq 是裁剪必须交出来的东西：裁剪不再自己 pop 掉了事，而是要把"遮掉哪一段"
    报给会话日志、由它写一条 `context/trimmed`。没有 seq 就只能猜到下标，
    而中间插进一条控制面事件，下标就错位一个。
    """
    units: list[list[tuple[int, Message]]] = []
    for node in nodes:
        if node[1].role == "tool" and units and is_tool_call_message(units[-1][0][1]):
            units[-1].append(node)
            continue
        units.append([node])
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


@dataclass(frozen=True, slots=True)
class BuiltContext:
    """一次装配的结果，以及"为了放得下丢了什么"。

    `dropped_seqs` 交给会话日志写成 `context/trimmed`（一条 surface replace）。
    装配本身是纯函数——同样的节点、同样的预算，永远得到同样的结果——所以重放
    日志能复现出同一份请求。**这里的"纯"是这条不变量成立的全部理由**：
    一旦装配悄悄改状态（比如以前往 system 里补一句"已省略"），请求就不再能从
    日志推导出来，事后也没有任何东西能解释模型为什么"忘了"。
    """

    messages: tuple[Message, ...]
    dropped_units: int = 0
    dropped_seqs: tuple[int, ...] = ()
    dropped_chars: int = 0

    @property
    def trimmed(self) -> bool:
        return self.dropped_units > 0


class ContextBuilder:
    def __init__(self, *, max_chars: int = 160_000, min_units: int = 2) -> None:
        self._max_chars = max_chars
        self._min_units = min_units

    @property
    def max_chars(self) -> int:
        return self._max_chars

    def build(self, nodes: Sequence[tuple[int, Message]]) -> BuiltContext:
        """装配一次请求要发的消息。

        参数是**带 seq 的节点**而不是 `(system, messages)` 两个参数。这是刻意的：
        system 必须作为节点出现在这里面，也就是说它必须来自日志。以前它作为独立
        参数传入，于是谁都能临时拼一个没入过院的 system——那正是"模型看到的东西
        无法从日志复现"的入口。现在这个入口在签名上就不存在了。
        """
        system: tuple[int, Message] | None = None
        rest: list[tuple[int, Message]] = []
        for node in nodes:
            if system is None and node[1].role == "system":
                system = node
                continue
            rest.append(node)

        units = group_node_units(rest)
        # 图从最新的往前数，留满 `KEEP_IMAGES` 张为止。必须排在预算计算**之前**：
        # 先裁剪再收窄，会让已经被占位替换的图还占着预算，多裁掉几组本来放得下的消息。
        remaining = KEEP_IMAGES
        for unit in reversed(units):
            for position in range(len(unit) - 1, -1, -1):
                seq, message = unit[position]
                images = count_images(message)
                unit[position] = (seq, keep_last_images(message, remaining))
                remaining = max(0, remaining - images)

        budget = self._max_chars - (estimate_chars([system[1]]) if system else 0)
        total = sum(_unit_chars(unit) for unit in units)
        dropped: list[list[tuple[int, Message]]] = []
        while total > budget and len(units) > self._min_units:
            removed = units.pop(0)
            total -= _unit_chars(removed)
            dropped.append(removed)

        messages: list[Message] = []
        if system is not None:
            messages.append(system[1])
        messages.extend(message for unit in units for _, message in unit)
        return BuiltContext(
            messages=tuple(messages),
            dropped_units=len(dropped),
            dropped_seqs=tuple(seq for unit in dropped for seq, _ in unit),
            dropped_chars=sum(_unit_chars(unit) for unit in dropped),
        )


def _unit_chars(unit: Sequence[tuple[int, Message]]) -> int:
    return sum(estimate_chars([message]) for _, message in unit)
