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

import json
from collections.abc import Sequence
from dataclasses import dataclass

from universal_agent.model.types import (
    AssistantMessage,
    ImageBlock,
    Message,
    ReasoningBlock,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    UserMessage,
)

# 一张图在请求里折算成多少字符。长边 1600 的 JPEG 约 110KB，本地 9B 模型看一张图
# 要花上千个视觉 token。原先图片记 0 字符，等于告诉预算"图片不要钱"：
# 每次观察都带图之后，图是会话里长得最快的东西，而预算对此毫无察觉。
IMAGE_CHARS = 8_000
# 一次请求里最多保留几张图。模型真正用得上的只有最近这几张（当前屏幕、上一步没成功时
# 的"动作后的屏幕"）；更早的画面既贵又不再指导下一步。
KEEP_IMAGES = 2
_IMAGE_PLACEHOLDER = "（更早的截图已省略：请求里只保留最近两张画面）"
# 硬上限的最后手段：当前任务组本身超预算时，按字符截断单条消息正文（保留头尾与
# 截断标记）；详细原文仍在会话日志（`seq:<编号>`）与工作区文件里，可回查。
_TRUNCATION_MIN_CHARS = 24
_TRUNCATION_HEAD_RATIO = 2 / 3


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
    """估算消息真正发出去时的字符占用（含协议包装，宁可略高不可低估）。

    先前的实现只按 `len(text)` 加固定 24 字估算结构：角色前缀、工具调用
    `<tool_call name=...>{json}</tool_call>` 包装、tool 消息的 `tool_call_id`
    都没算进去，于是一次带 9 个工具往返的请求实测比估算多出几百字，
    `max_chars` 这个"硬上限"实际被突破。这里把每一项按线上格式显式计入，
    使 `max_chars` 对完整请求文本成立（工具 schema 仍由调用方单独核算）。
    """
    total = 0
    for message in messages:
        role_overhead = len(getattr(message, "role", "")) + 3  # "[role] "
        total += max(24, role_overhead)  # 角色/结构的固定开销，低估会让长会话反复超限
        total += len(message.text)
        total += IMAGE_CHARS * count_images(message)
        if isinstance(message, AssistantMessage):
            for call in message.tool_calls:
                try:
                    args_text = json.dumps(call.arguments, ensure_ascii=False)
                except Exception:
                    args_text = str(call.arguments)
                # "\n<tool_call name=" + name + ">" + args + "</tool_call>"
                total += len(call.name) + len(args_text) + len("\n<tool_call name=></tool_call>")
        elif isinstance(message, ToolResultMessage):
            # " tool_call_id=" + id
            total += len(message.tool_call_id) + len(" tool_call_id=")
    return total


@dataclass(frozen=True, slots=True)
class BuiltContext:
    """一次装配的结果，以及"为了放得下丢了什么"。

    `dropped_seqs` 交给会话日志写成 `context/trimmed`（一条 surface replace）。
    装配本身是纯函数——同样的节点、同样的预算，永远得到同样的结果——所以重放
    日志能复现出同一份请求。**这里的"纯"是这条不变量成立的全部理由**：
    一旦装配悄悄改状态（比如以前往 system 里补一句"已省略"），请求就不再能从
    日志推导出来，事后也没有任何东西能解释模型为什么"忘了"。

    `summary` 是**单独注入**的压缩摘要，不进 `dropped_seqs`。它曾经只是消息列表
    里的一个节点，位置在区间起点——也就是队首，于是裁剪的第一刀恰好砍在它身上，
    而这次裁剪会把它写成 `context_trimmed` 永久遮蔽掉。结果是最坏的一种：
    原文被压缩遮了，摘要被裁剪遮了，模型两样都没有，日志里一切正常。
    现在它和 system 一样是"预算里扣、但永远不裁"的部分。

    `system_chars` 是 system 实际占用的字符数，供调用方判断"不可裁剪的那部分
    是不是已经吃掉了太多预算"——那是唯一无法靠裁剪自愈的一类超限。

    另外三个数是为了**分类记账**：五部分里"近期对话"和"当前任务"共用同一个容器
    （消息列表），不分开算就没法回答"任务本身占了多少、历史占了多少"。统计口径必须
    是装配后的**实际**字符数，而不是配置里的上限——上限是承诺，实际占用才是事实。
    """

    messages: tuple[Message, ...]
    dropped_units: int = 0
    dropped_seqs: tuple[int, ...] = ()
    dropped_chars: int = 0
    summary: Message | None = None
    system_chars: int = 0
    summary_chars: int = 0
    snapshot_chars: int = 0
    # 当前任务组（最后一条 user 消息所在的那一组）的字符数。整段历史里没有 user
    # 消息时是 0——那种情况下没有任务，也就没有可保护的额度。
    task_chars: int = 0
    # 裁剪后仍在上下文里的、当前任务**之前**的消息字符数。
    history_chars: int = 0
    # 为了满足 max_chars 硬上限而截断（不是整组丢弃）的消息量。
    truncated_chars: int = 0
    truncated_seqs: tuple[int, ...] = ()

    @property
    def trimmed(self) -> bool:
        return self.dropped_units > 0

    @property
    def truncated(self) -> bool:
        return self.truncated_chars > 0


class ContextBuilder:
    def __init__(
        self,
        *,
        max_chars: int = 160_000,
        min_units: int = 2,
        recall_hint: bool = False,
    ) -> None:
        self._max_chars = max_chars
        self._min_units = min_units
        # 仅当任务回查工具真的可用时才在截断标记里点名 task_recall，
        # 避免给模型推荐一个当前装配里根本不存在的工具。
        self._recall_hint = recall_hint

    @property
    def max_chars(self) -> int:
        return self._max_chars

    def build(
        self,
        nodes: Sequence[tuple[int, Message]],
        *,
        summary: Message | None = None,
        runtime_snapshot: UserMessage | None = None,
    ) -> BuiltContext:
        """装配一次请求要发的消息。

        参数是**带 seq 的节点**而不是 `(system, messages)` 两个参数。这是刻意的：
        system 必须作为节点出现在这里面，也就是说它必须来自日志。以前它作为独立
        参数传入，于是谁都能临时拼一个没入过院的 system——那正是"模型看到的东西
        无法从日志复现"的入口。现在这个入口在签名上就不存在了。

        `summary` 是当前可见的压缩摘要，由调用方从**日志里的 compaction 事件**读出。
        它被当作与 system 同级的部分：扣预算，但永不裁剪。为什么不从 `nodes` 里按
        seq 抽出来——因为抽不出来才是问题所在：摘要的身份 seq 是它自己的（写在日志
        末尾），而它的**位置**在区间起点。裁剪要遮蔽的那一段按位置算，恰好跨过了
        这个身份 seq，于是摘要会被顺带遮蔽（`fold_surface_nodes` 里
        `replacement.seq not in shadowed` 那一关过不去）。换句话说，"按 seq 抽出"
        和"被裁剪遮蔽"是同一件事的两个说法。所以它从事件直接注入，不经过 surface。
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

        system_chars = estimate_chars([system[1]]) if system else 0
        summary_chars = estimate_chars([summary]) if summary else 0
        snapshot_chars = estimate_chars([runtime_snapshot]) if runtime_snapshot is not None else 0
        budget = self._max_chars - system_chars - summary_chars - snapshot_chars
        total = sum(_unit_chars(unit) for unit in units)
        # 裁剪从头部开始，但**最后一条 user 消息所在的组必须留下**——它是本轮的任务。
        # 只靠 `min_units` 挡不住：那个数字数的是"还剩几组"，不是"任务还在不在"。
        # `[user, asst(tool), tool, asst(tool), tool]` 剩两组时，留下的是两轮工具往返，
        # user 消息已经没了，请求变成"system + 工具结果"——模型没有任务可做，
        # 而日志里看不出任何异常。宁可让请求超预算（上游会 400，进而触发压缩），
        # 也不要发一个没有任务的请求：后者是静默的，前者是响亮的。
        # `task_index` 为 None 表示整段历史里根本没有 user 消息（续跑、纯工具回放），
        # 没有可保护的东西，按原规则照常裁。
        task_index = _last_user_unit(units)
        dropped: list[list[tuple[int, Message]]] = []
        # 硬上限：优先整组裁掉最旧的历史，但不再因为 `task_index == 0` 就完全停手——
        # 只要还剩不止一个组，就能从头部裁；当前任务组最终必须留下。
        while total > budget and len(units) > 1 and (task_index is None or task_index != 0):
            removed = units.pop(0)
            total -= _unit_chars(removed)
            dropped.append(removed)
            if task_index is not None and task_index > 0:
                task_index -= 1

        # 剩下来的组仍然超预算：说明当前任务组自身（本轮多条工具往返或超大工具结果）
        # 就超过了 `max_chars`。从最旧的组/消息开始截断正文，保留头尾与回查提示，
        # 让 `max_chars` 真正成为请求字符上限，而不是"大致接近"。
        truncated_chars = 0
        truncated_seqs: list[int] = []
        if total > budget:
            units, total, truncated_chars, truncated_seqs = _truncate_units(
                units, total, budget, recall_hint=self._recall_hint
            )

        messages: list[Message] = []
        if system is not None:
            messages.append(system[1])
        if runtime_snapshot is not None:
            messages.append(runtime_snapshot)
        if summary is not None:
            messages.append(summary)
        messages.extend(message for unit in units for _, message in unit)

        # 记账放在裁剪之后：留下多少才算多少。`task_index` 只在 `is not None` 时有效，
        # 且裁剪可能把它挪到队首（那时它就是 0），所以直接按下标取当前剩余列表。
        remaining = sum(_unit_chars(unit) for unit in units)
        task_chars = 0
        if task_index is not None and 0 <= task_index < len(units):
            task_chars = _unit_chars(units[task_index])
        return BuiltContext(
            messages=tuple(messages),
            dropped_units=len(dropped),
            dropped_seqs=tuple(seq for unit in dropped for seq, _ in unit),
            dropped_chars=sum(_unit_chars(unit) for unit in dropped),
            summary=summary,
            system_chars=system_chars,
            summary_chars=summary_chars,
            snapshot_chars=snapshot_chars,
            task_chars=task_chars,
            history_chars=max(0, remaining - task_chars),
            truncated_chars=truncated_chars,
            truncated_seqs=tuple(truncated_seqs),
        )


def _truncation_marker(seq: int, removed: int, *, recall_hint: bool = False) -> str:
    if recall_hint:
        return (
            f"…（中间已截断 {removed} 字；完整原文可用 task_recall 查 seq:{seq} 或重新读取原文件）…"
        )
    return f"…（中间已截断 {removed} 字；原消息 seq:{seq}，可在会话日志回查或重新读取原文件）…"


def _truncate_message(
    message: Message, seq: int, target_chars: int, *, recall_hint: bool = False
) -> Message:
    """把消息文本压到 `target_chars` 以内（保留头尾与回查标记），图片块原样保留。"""
    text = message.text
    if len(text) <= target_chars:
        return message
    # 标记长度随 removed 位数变化，迭代一次让最终长度落在目标内。
    removed = len(text) - target_chars
    marker = _truncation_marker(seq, removed, recall_hint=recall_hint)
    keep = max(1, target_chars - len(marker))
    removed = len(text) - keep
    marker = _truncation_marker(seq, removed, recall_hint=recall_hint)
    keep = max(1, target_chars - len(marker))
    head = int(keep * _TRUNCATION_HEAD_RATIO)
    tail = keep - head
    new_text = text[:head] + marker + (text[-tail:] if tail > 0 else "")
    blocks: list[object] = [TextBlock(text=new_text)]
    blocks.extend(block for block in message.content if not isinstance(block, TextBlock))
    return message.model_copy(update={"content": blocks})


def _shrink_json_values(value: object, limit: int) -> object:
    """递归截断 JSON 结构里的长字符串，保持结构合法；用于历史工具调用参数的预览。"""
    if isinstance(value, str):
        if len(value) <= limit:
            return value
        head = max(1, int(limit * _TRUNCATION_HEAD_RATIO))
        tail = max(0, limit - head)
        return value[:head] + "…（参数已截断）…" + (value[-tail:] if tail > 0 else "")
    if isinstance(value, list):
        return [_shrink_json_values(item, limit) for item in value]
    if isinstance(value, dict):
        return {key: _shrink_json_values(item, limit) for key, item in value.items()}
    return value


def _truncate_tool_call_args(message: Message, excess: int) -> Message:
    """把历史 assistant 消息里的工具调用参数压到更短（只影响请求视图，不改日志）。

    参数通常是 write_file 的整段正文——在历史里它既贵又已被工具结果/产物取代。
    按超出量逐步收紧字符串上限，保留头尾与合法 JSON 结构；原文仍在会话日志
    （`seq:<编号>`）里可回查。绝不触碰当步尚未执行的实时参数。
    """
    if not isinstance(message, AssistantMessage) or not message.tool_calls:
        return message
    old_cost = estimate_chars([message])
    current = message
    # 逐档缩短字符串上限，直到总估算降到 old_cost - excess 以下或无法再减。
    for limit in (480, 240, 120, 60, 24, 8):
        calls: list[TextBlock | ReasoningBlock | ToolCallBlock] = []
        for block in current.content:
            if isinstance(block, ToolCallBlock) and block.type == "tool_call":
                shrunk = _shrink_json_values(block.arguments, limit)
                calls.append(
                    block.model_copy(
                        update={
                            "arguments": shrunk if isinstance(shrunk, dict) else block.arguments
                        }
                    )
                )
            else:
                calls.append(block)
        candidate = current.model_copy(update={"content": calls})
        new_cost = estimate_chars([candidate])
        current = candidate
        if new_cost <= old_cost - excess:
            break
    return current


def _truncate_units(
    units: list[list[tuple[int, Message]]],
    total: int,
    budget: int,
    *,
    recall_hint: bool = False,
) -> tuple[list[list[tuple[int, Message]]], int, int, list[int]]:
    """把剩余消息组压进预算：从最旧组、组内最旧消息开始截断，绝不丢弃 user 消息。

    当前任务指令（最新一条 user 消息）**最后**才允许截断：预算紧张时它一旦被压成头尾
    片段，模型会丢失"要做什么"的关键要求（真实验证中出现过只保留 100 余字任务说明、
    模型反复重读 SPEC 的现象）。因此顺序是：非 user（工具结果/assistant）→ 更早的
    user 消息 → 历史工具调用参数 → 最后才截当前任务指令；只有前几步都压不下来时才动它，
    硬上限仍然成立。
    """
    truncated_chars = 0
    truncated_seqs: list[int] = []
    latest_user_seq: int | None = None
    for unit in units:
        for seq, message in unit:
            if message.role == "user":
                latest_user_seq = seq

    def _truncate_text_messages(*, allow_user: bool, only_latest: bool | None = None) -> bool:
        nonlocal total, truncated_chars
        for unit in units:
            for message_index, (seq, message) in enumerate(unit):
                if total <= budget:
                    return True
                is_user = message.role == "user"
                if not allow_user and is_user:
                    continue
                if allow_user and only_latest is not None:
                    if only_latest and seq != latest_user_seq:
                        continue
                    if not only_latest and seq == latest_user_seq:
                        continue
                text = message.text
                if len(text) <= _TRUNCATION_MIN_CHARS:
                    continue
                excess = total - budget
                target = max(_TRUNCATION_MIN_CHARS, len(text) - excess)
                if target >= len(text):
                    continue
                new_message = _truncate_message(message, seq, target, recall_hint=recall_hint)
                old_cost = estimate_chars([message])
                new_cost = estimate_chars([new_message])
                if new_cost >= old_cost:
                    continue
                unit[message_index] = (seq, new_message)
                total -= old_cost - new_cost
                truncated_chars += max(0, old_cost - new_cost)
                if seq not in truncated_seqs:
                    truncated_seqs.append(seq)
        return total <= budget

    # 1) 先只截非 user 消息（工具结果/assistant 文本）。
    if _truncate_text_messages(allow_user=False):
        return units, total, truncated_chars, truncated_seqs
    # 2) 仍不够再截更早的 user 消息（保留当前任务指令完整）。
    if _truncate_text_messages(allow_user=True, only_latest=False):
        return units, total, truncated_chars, truncated_seqs
    # 3) 文本截完仍超：历史工具调用参数（如 write_file 正文）占了大头，按需收紧。
    if total > budget:
        for unit in units:
            for message_index, (seq, message) in enumerate(unit):
                if total <= budget:
                    break
                if not (isinstance(message, AssistantMessage) and message.tool_calls):
                    continue
                old_cost = estimate_chars([message])
                new_message = _truncate_tool_call_args(message, total - budget)
                new_cost = estimate_chars([new_message])
                if new_cost >= old_cost:
                    continue
                unit[message_index] = (seq, new_message)
                total -= old_cost - new_cost
                truncated_chars += max(0, old_cost - new_cost)
                if seq not in truncated_seqs:
                    truncated_seqs.append(seq)
    # 4) 最后兜底才截当前任务指令，保证 max_chars 仍是硬上限。
    if total > budget:
        _truncate_text_messages(allow_user=True, only_latest=True)
    return units, total, truncated_chars, truncated_seqs


def _unit_chars(unit: Sequence[tuple[int, Message]]) -> int:
    return sum(estimate_chars([message]) for _, message in unit)


def _last_user_unit(units: Sequence[Sequence[tuple[int, Message]]]) -> int | None:
    """最后一个含 user 消息的消息组下标。没有则 `None`。

    返回下标而不是消息本身：裁剪只能从头**连续**地砍（`context_trimmed` 记的是一个
    闭区间），所以"保护某条消息"必须表达成"砍到这里为止"，不能表达成"跳过它"。
    """
    for index in range(len(units) - 1, -1, -1):
        if any(message.role == "user" for _, message in units[index]):
            return index
    return None
