"""执行证据查询：从 `task_id` 走到它真正跑过的那些工具调用。

**为什么要有这个模块**：`turn/start` 上记了 `task_id`，工具事件上记了 `turn`/`step`，
但"这个任务到底做了什么"这件事此前没有任何地方能回答——想查就得自己在事件流里
连做四跳过滤，而每一跳的字段名都不一样（`data["task_id"]` → `data["turn"]` →
`data["step"]` → `tool/call` 的 `tool_call_id` 对 `tool/result` 的 `message.tool_call_id`）。
把这条链写成函数，是为了让 P1 的 Task 验收和今天的排查**用同一段代码**，
而不是各写一遍再各自漏一跳。

一次只读一份完整会话日志，不持久化索引。工具 ID 可跨轮复用，回指又是由
最近一次同名调用推得的。先按物理轮次、事件序号和调用 ID 联合核实，最后
才按任务筛选。历史记录缺少回指只列调用，不推测成功或失败。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from universal_agent.kernel.errors import SessionError
from universal_agent.model.types import ToolResultMessage
from universal_agent.session.events import (
    SessionEvent,
    SessionEventType,
    TurnEndReason,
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

    def calls_with_results(self) -> Iterator[tuple[SessionEvent, SessionEvent | None]]:
        """按调用顺序，不假定并行结果也按该顺序到达。"""
        results = {event.data["call_seq"]: event for event in self.tool_results}
        for call in self.tool_calls:
            yield call, results.get(call.seq)


def _positive(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _starts(
    events: Sequence[SessionEvent], formal_id: str | None = None
) -> dict[int, SessionEvent]:
    """概览也走同一轮次归属规则，但不必解码工具结果。"""
    starts: dict[int, SessionEvent] = {}
    invalid: set[int] = set()
    current: int | None = None
    for event in events:
        if formal_id is not None and event.type is SessionEventType.GOAL_CHANGE:
            goal = event.data.get("goal")
            if isinstance(goal, dict) and goal.get("id") == formal_id:
                # 两种驱动都写 turn/start.task_id；重名时仅凭日志不能消歧。
                return {}
        if event.type is SessionEventType.TURN_START:
            current = _positive(event.data.get("turn"))
            if current is not None:
                if current in starts:
                    invalid.add(current)
                starts[current] = event
        elif event.type is SessionEventType.TURN_END:
            closed = _positive(event.data.get("turn"))
            if closed != current:
                # 重复、提前或跨界的收尾不能以“第一条为准”认定结局。
                if closed is not None:
                    invalid.add(closed)
                if current is not None:
                    invalid.add(current)
            current = None
    for turn in invalid:
        starts.pop(turn, None)
    return starts


def turns_of_task(
    events: Sequence[SessionEvent], task_id: str, *, formal: bool = False
) -> list[int]:
    """该会话中可明确归属的轮次；空列表不代表从未执行。"""
    starts = _starts(events, task_id if formal else None)
    return [turn for turn, start in starts.items() if start.data.get("task_id") == task_id]


def evidence_of_turn(events: Sequence[SessionEvent], turn: int) -> TurnEvidence:
    """一轮的完整证据。turn 不存在时返回一条空记录（steps 与工具都是空的）。"""
    return next(
        (item for item in _evidence(events, _starts(events)) if item.turn == _positive(turn)),
        TurnEvidence(turn, None, None, (), (), (), None),
    )


def evidence_for_task(
    events: Sequence[SessionEvent], task_id: str, *, formal: bool = False
) -> list[TurnEvidence]:
    """`task_id → turn → step → tool event`，只遍历一次各轮内容。"""
    rows = evidence_in_session(events, formal_id=task_id if formal else None)
    return [item for item in rows if item.task_id == task_id]


def evidence_in_session(
    events: Sequence[SessionEvent], *, formal_id: str | None = None
) -> Iterator[TurnEvidence]:
    """同一配对规则下的全部轮次，供跨任务排歧。formal_id 仅作旧目标冲突检查。"""
    return _evidence(events, _starts(events, formal_id))


@dataclass(slots=True)
class _ToolClaims:
    """跨界声明也能否决归属，但不能代替真正落在轮内的事件。"""

    calls: Counter[tuple[int, str]] = field(default_factory=Counter)
    results: Counter[tuple[int, str]] = field(default_factory=Counter)
    refs: Counter[int] = field(default_factory=Counter)

    @classmethod
    def index(cls, events: Sequence[SessionEvent]) -> _ToolClaims:
        claims = cls()
        physical = None
        for event in events:
            if event.type is SessionEventType.TURN_START:
                physical = _positive(event.data.get("turn"))
            elif event.type is SessionEventType.TURN_END:
                physical = None
            elif event.type in (SessionEventType.TOOL_CALL, SessionEventType.TOOL_RESULT):
                ids = {event.tool_call_id(message="none")}
                bucket = claims.calls
                if event.type is SessionEventType.TOOL_RESULT:
                    bucket = claims.results
                    ids.add(event.tool_call_id(message="only"))
                    seq = event.data.get("call_seq")
                    if type(seq) is int:
                        claims.refs[seq] += 1
                for turn in {physical, _positive(event.data.get("turn"))}:
                    if turn is not None:
                        for cid in ids:
                            if cid:
                                bucket[turn, cid] += 1
        return claims


def _evidence(
    events: Sequence[SessionEvent], starts: dict[int, SessionEvent]
) -> Iterator[TurnEvidence]:
    if not starts:
        return
    claims = _ToolClaims.index(events)
    # 旧轮的悬空调用也可能被最近同名调用吸走结果；不能先按任务过滤。
    unresolved: set[str] = set()
    start: SessionEvent | None = None
    begin = 0
    for index, event in enumerate(events):
        if event.type not in (SessionEventType.TURN_START, SessionEventType.TURN_END):
            if start is None and event.type is SessionEventType.TOOL_CALL:
                unresolved.add(event.tool_call_id() or "")
            continue
        if start is not None:
            yield _collect(start, events[begin:index], event, unresolved, claims)
        start = None
        if event.type is SessionEventType.TURN_START:
            number = _positive(event.data.get("turn"))
            if number is not None and starts.get(number) is event:
                start, begin = event, index + 1
    if start is not None:
        yield _collect(start, events[begin:], None, unresolved, claims)


def _collect(
    start: SessionEvent,
    body: Sequence[SessionEvent],
    end: SessionEvent | None,
    unresolved: set[str],
    claims: _ToolClaims,
) -> TurnEvidence:
    turn = _positive(start.data["turn"])
    assert turn is not None  # _starts 已排除缺失、伪整数和重复轮号。
    steps: dict[int, None] = {}
    calls: list[SessionEvent] = []
    candidates: dict[str, SessionEvent] = {}
    results: list[SessionEvent] = []
    for event in body:
        step = _positive(event.data.get("step"))
        belongs = (
            _positive(event.data.get("turn")) == turn
            and step is not None
            and start.seq < event.seq
            and (end is None or event.seq < end.seq)
        )
        if event.type is SessionEventType.STEP_START and belongs and step is not None:
            steps[step] = None
        elif event.type is SessionEventType.TOOL_CALL:
            cid = event.tool_call_id()
            if cid and cid.strip():
                if belongs:
                    calls.append(event)
                    candidates[cid] = event
                else:
                    unresolved.add(cid)
        elif event.type is SessionEventType.TOOL_RESULT:
            mid = event.tool_call_id(message="only")
            top = event.tool_call_id(message="none")
            call = candidates.get(mid) if mid else None
            seq = event.data.get("call_seq")
            if (
                not belongs
                or call is None
                or not mid
                or mid in unresolved
                or claims.calls[turn, mid] != 1
                or claims.results[turn, mid] != 1
                or ("tool_call_id" in event.data and top != mid)
                or type(seq) is not int
                or seq != call.seq
                or seq >= event.seq
                or claims.refs[seq] != 1
                or step != call.data.get("step")
            ):
                continue
            try:
                if isinstance(event.message(), ToolResultMessage):
                    results.append(event)
            except SessionError:
                continue

    unresolved.update(candidates)
    unresolved.difference_update(result.tool_call_id(message="only") or "" for result in results)
    reason = None
    if (
        end is not None
        and end.type is SessionEventType.TURN_END
        and _positive(end.data.get("turn")) == turn
        and end.seq > start.seq
    ):
        reason = next((r for r in TurnEndReason if r.value == end.data.get("reason")), None)
    return TurnEvidence(
        turn,
        _str_or_none(start.data.get("task_id")),
        _str_or_none(start.data.get("trigger")),
        tuple(steps),
        tuple(calls),
        tuple(results),
        reason,
    )


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


__all__ = [
    "TurnEvidence",
    "evidence_for_task",
    "evidence_in_session",
    "evidence_of_turn",
    "turns_of_task",
]
