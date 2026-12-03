"""Surface 折叠：事件流 → 模型实际看到的消息序列。

**这是"日志即事实"的落地点**：agent 不维护 `messages` 列表，每次请求前都从这里重算。
所以本函数必须是纯函数、可重放、且对 `replace` 遮蔽的处理完全确定。

规则：

- 只有 5 类消息事件能成为节点（`system/developer/user/assistant/tool_result`）。
- `surface.replace{start,end}` 表示"把 [start,end] 这段节点遮蔽掉，用我这条代替"；
  被遮蔽的事件仍留在日志里，靠 `source_event_seqs` 追溯（影子计费需要它）。
- 区间的 seq 必须真实存在且 `start <= end`，否则是日志损坏，直接报错而不是跳过。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from universal_agent.kernel.errors import ErrorCode, SessionError
from universal_agent.llm.types import Message
from universal_agent.session.events import (
    SessionEvent,
    SurfaceReplace,
    is_message_event,
)


@dataclass(frozen=True, slots=True)
class SurfaceFold:
    messages: tuple[Message, ...]
    shadowed_seqs: frozenset[int]


def fold_surface(events: Sequence[SessionEvent]) -> list[Message]:
    return list(fold_surface_detailed(events).messages)


def fold_surface_detailed(events: Sequence[SessionEvent]) -> SurfaceFold:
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

    messages: list[Message] = []
    for event in events:
        if event.seq in shadowed or not is_message_event(event):
            continue
        messages.append(event.message())

    return SurfaceFold(messages=tuple(messages), shadowed_seqs=frozenset(shadowed))
