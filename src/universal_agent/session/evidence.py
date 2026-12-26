"""执行证据查询：从 `task_id` 走到它真正跑过的那些工具调用。

**为什么要有这个模块**：`turn/start` 上记了 `task_id`，工具事件上记了 `turn`/`step`，
但"这个任务到底做了什么"这件事此前没有任何地方能回答——想查就得自己在事件流里
连做四跳过滤，而每一跳的字段名都不一样（`data["task_id"]` → `data["turn"]` →
`data["step"]` → `tool/call` 的 `tool_call_id` 对 `tool/result` 的 `message.tool_call_id`）。
把这条链写成函数，是为了让 P1 的 Task 验收和今天的排查**用同一段代码**，
而不是各写一遍再各自漏一跳。

**没有索引、没有缓存**：全部从事件流线性重算。事件流是事实，索引是派生物；
在还没有人真的需要毫秒级查询之前，先保证"算得对"比"算得快"重要。

**`tool/result` 为什么按 tool_call_id 回连而不是按 turn**：FIX-05 之后
`ToolResultData` 已带 `turn`/`step`/`call_seq`（由 `SessionLog.tool_result`
在生产端回填），但旧日志没有这些字段（读取时为 None），且并发工具之间
`turn`/`step` 并不唯一——`tool_call_id` 对 `message.tool_call_id` 仍是唯一
不会在并发工具之间张冠李戴的键。所以配对键维持不变，新字段只用于校验。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from universal_agent.session.events import (
    SessionEvent,
    SessionEventType,
    TurnEndReason,
    int_field,
    message_tool_call_id,
)

# 载荷里带 `turn` 的事件类型。列成常量而不是逐个 `if`：新增一种带 turn 的事件时，
# 忘了加进这里会表现为"查不到"，而不是一个明显的错误——所以要有一处显式清单。
_TURN_SCOPED: frozenset[SessionEventType] = frozenset(
    {
        SessionEventType.TURN_START,
        SessionEventType.TURN_END,
        SessionEventType.STEP_START,
        SessionEventType.STEP_END,
        SessionEventType.TOOL_CALL,
        SessionEventType.TOOL_START,
    }
)


@dataclass(frozen=True, slots=True)
class TurnEvidence:
    """一轮执行的可核对记录。

    字段刻意只放**日志里能直接读到的事实**：没有任何"推断出来的结论"。
    "这轮算不算成功"是调用方的事——把结论固化在这里，就等于让这一层替
    未来那个验收器做决定。
    """

    turn: int
    task_id: str | None
    trigger: str | None
    steps: tuple[int, ...]
    tool_calls: tuple[SessionEvent, ...]
    tool_results: tuple[SessionEvent, ...]
    end_reason: TurnEndReason | None


def turns_of_task(events: Sequence[SessionEvent], task_id: str) -> list[int]:
    """这个 task 触发过哪几轮，按发生顺序。空列表表示"没跑过"。

    空列表与"跑过但什么都没做"是两件事：前者连 turn 都没有，后者有 turn 与
    `turn/end`。用 `evidence_for_task` 能区分（它给出的是轮次记录）。
    """
    turns: list[int] = []
    for event in events:
        if event.type is not SessionEventType.TURN_START:
            continue
        if event.data.get("task_id") != task_id:
            continue
        turn = int_field(event.data, "turn")
        if turn is not None and turn not in turns:
            turns.append(turn)
    return turns


def evidence_of_turn(events: Sequence[SessionEvent], turn: int) -> TurnEvidence:
    """一轮的完整证据。turn 不存在时返回一条空记录（steps 与工具都是空的）。"""
    start = next(
        (
            event
            for event in events
            if event.type is SessionEventType.TURN_START and int_field(event.data, "turn") == turn
        ),
        None,
    )
    end = next(
        (
            event
            for event in events
            if event.type is SessionEventType.TURN_END and int_field(event.data, "turn") == turn
        ),
        None,
    )
    steps: list[int] = []
    calls: list[SessionEvent] = []
    for event in events:
        if event.type not in _TURN_SCOPED or int_field(event.data, "turn") != turn:
            continue
        if event.type is SessionEventType.STEP_START:
            step = int_field(event.data, "step")
            if step is not None and step not in steps:
                steps.append(step)
        elif event.type is SessionEventType.TOOL_CALL:
            calls.append(event)

    call_ids = {str(event.data.get("tool_call_id", "")) for event in calls}
    results = [
        event
        for event in events
        if event.type is SessionEventType.TOOL_RESULT and _result_call_id(event) in call_ids
    ]

    reason: TurnEndReason | None = None
    if end is not None:
        raw = end.data.get("reason")
        # 未知取值不抛：日志里出现一个读不懂的 reason 时，能把其余证据交出来
        # 比为了这一格让整个查询失败有用得多。
        reason = next((r for r in TurnEndReason if r.value == raw), None)

    return TurnEvidence(
        turn=turn,
        task_id=_str_or_none(start.data.get("task_id")) if start is not None else None,
        trigger=_str_or_none(start.data.get("trigger")) if start is not None else None,
        steps=tuple(steps),
        tool_calls=tuple(calls),
        tool_results=tuple(results),
        end_reason=reason,
    )


def evidence_for_task(events: Sequence[SessionEvent], task_id: str) -> list[TurnEvidence]:
    """`task_id → turn → step → tool event` 的完整链路。"""
    return [evidence_of_turn(events, turn) for turn in turns_of_task(events, task_id)]


def _result_call_id(event: SessionEvent) -> str:
    raw = event.data.get("message")
    if not isinstance(raw, dict):
        return ""
    # 旧日志按 str(...) 强转（缺失→""，显式 None→"None"），保留该口径。
    return message_tool_call_id(raw, coerce=True) or ""


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


__all__ = ["TurnEvidence", "evidence_for_task", "evidence_of_turn", "turns_of_task"]
