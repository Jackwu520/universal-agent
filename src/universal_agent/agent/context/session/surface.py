"""Surface 折叠：事件流 → 模型实际看到的消息序列。

**这是"日志即事实"的落地点**：agent 不维护 `messages` 列表，每次请求前都从这里重算。
所以本函数必须是纯函数、可重放、且对 `replace` 遮蔽的处理完全确定。

规则：

- 消息事件（system/developer/user/assistant/tool_result/compaction）成为节点。
- `surface.replace{start,end}` 表示"把 [start,end] 这段遮蔽掉，用我这条代替"；
  被遮蔽的事件仍留在日志里，靠 `source_event_seqs` 追溯（影子计费需要它）。
- **代替者的位置是区间的起点，不是它自己的 seq。** 这是本文件唯一容易写错的地方：
  摘要事件总是写在日志末尾（seq 最大），但它在语义上属于被它取代的那段历史的开头。
  若按自身的 seq 排序，模型会先看到"最近发生的事"、再看到"更早的摘要"——顺序颠倒，
  而且不会报错，只会让模型把已经结束的事情当成刚发生的。
- 区间的 seq 必须真实存在且 `start <= end`，否则是日志损坏，直接报错而不是跳过。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from universal_agent.agent.context.session.events import (
    SessionEvent,
    SurfaceReplace,
    is_message_event,
)
from universal_agent.agent.intelligence.contracts.types import Message
from universal_agent.agent.kernel.exceptions.errors import ErrorCode, SessionError


@dataclass(frozen=True, slots=True)
class SurfaceFold:
    messages: tuple[Message, ...]
    shadowed_seqs: frozenset[int]


def fold_surface(events: Sequence[SessionEvent]) -> list[Message]:
    return [message for _, message in fold_surface_nodes(events)]


def fold_surface_nodes(events: Sequence[SessionEvent]) -> list[tuple[int, Message]]:
    """折叠后的节点，保留身份 seq。

    压缩需要知道"要遮蔽哪一段"，而那段历史在日志里的身份是 seq 区间，不是消息下标。
    用下标反查 seq，会在中间插进控制面事件（tool/call、approval）时错位一个——
    错位的后果是把还在用的工具结果遮掉，下一次请求直接 400。

    返回的 seq 用于再次压缩的区间端点：对摘要节点来说返回的是**摘要事件自身的 seq**
    而不是它取代的区间起点，这样二次压缩的区间仍然连续、且能正确地遮蔽掉这份摘要。

    **system 是单例，且固定排在队首。** 这条规则由 `_fold_system` 单独处理，原因有三：

    - provider 只有一个 system 位，历史里攒下多条 system 消息会让适配器无从选择；
    - 文本变了之后位置必须稳定。若按事件自身的 seq 就地输出，system 会跑到某条
      user 消息后面，前缀缓存整体失效——而 system 恰好在最前面，代价最大；
    - 遮蔽不影响它：压缩把某段历史遮掉时，system 必须仍然存在，否则模型会一段
      规则都没有地继续干活。
    """
    shadowed = _shadowed(events)
    at_start = _replacements_by_start(events)

    nodes: list[tuple[int, Message]] = []
    system: tuple[int, Message] | None = None
    for event in events:
        message = _system_of(event)
        if message is not None:
            # 后者覆盖前者。不看 shadowed：system 必须始终存在。
            system = (event.seq, message)
            continue
        replacement = at_start.get(event.seq)
        if replacement is not None:
            # 区间起点：输出"代替者"的消息。
            if replacement.seq not in shadowed:
                nodes.append((replacement.seq, replacement.message()))
            continue
        if event.seq in shadowed:
            continue
        if isinstance(event.surface, SurfaceReplace):
            # 摘要事件自身不在自己的 seq 处输出——它已经在上面的起点分支里出现过了。
            continue
        if is_message_event(event):
            nodes.append((event.seq, event.message()))
    return ([system] if system is not None else []) + nodes


def _system_of(event: SessionEvent) -> Message | None:
    """这条事件是不是一条 system 消息。不是则返回 None。

    单独成函数是为了把"取载荷可能抛"的风险收在一处：`message()` 对非消息事件会
    抛 `SESSION_CORRUPT`，这里必须先判类型。
    """
    if not is_message_event(event):
        return None
    message = event.message()
    return message if message.role == "system" else None



def fold_surface_detailed(events: Sequence[SessionEvent]) -> SurfaceFold:
    return SurfaceFold(
        messages=tuple(message for _, message in fold_surface_nodes(events)),
        shadowed_seqs=frozenset(_shadowed(events)),
    )


def _replacements_by_start(events: Sequence[SessionEvent]) -> dict[int, SessionEvent]:
    at_start: dict[int, SessionEvent] = {}
    for event in events:
        if isinstance(event.surface, SurfaceReplace):
            at_start[event.surface.start_seq] = event
    return at_start


def _shadowed(events: Sequence[SessionEvent]) -> set[int]:
    """算出所有被 `surface.replace` 遮蔽的 seq。校验集中在这里——
    两处各写一遍校验，迟早有一处漏掉"区间里有不存在的 seq"这种日志损坏。"""
    known = {event.seq for event in events}
    shadowed: set[int] = set()

    for event in events:
        if not isinstance(event.surface, SurfaceReplace):
            continue
        start, end = event.surface.start_seq, event.surface.end_seq
        if start > end:
            raise SessionError(
                f"invalid replace range {start}..{end} at seq {event.seq}",
                code=ErrorCode.SESSION_CORRUPT,
            )
        missing = [seq for seq in range(start, end + 1) if seq not in known]
        if missing:
            raise SessionError(
                f"replace range references missing seqs {missing[:3]} at seq {event.seq}",
                code=ErrorCode.SESSION_CORRUPT,
            )
        shadowed.update(range(start, end + 1))
    return shadowed
