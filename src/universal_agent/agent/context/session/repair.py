"""崩溃修复：把"没写完的会话"修成"可以继续的会话"。

修复不是猜：每条规则都对应 §7.3 恢复矩阵里一个**确定的日志现场**。
输出是待追加的事件列表，再由 `SessionLog` 按正常路径写入——修复事件与正常运行产生的事件
在日志里长得一模一样，没有"修复专用格式"。

两个必须区分的工具结果错误码：

- `TOOL_NOT_STARTED`：只有 `tool/call`，没有 `tool/start` → 工具肯定没跑，安全重试。
- `TOOL_OUTCOME_UNKNOWN`：有 `tool/start`，没有 `tool/result` → 可能已经产生副作用（写了文件、发了请求），
  不能自动重试，必须让模型或用户去核实。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from universal_agent.agent.context.session.events import (
    SessionEvent,
    SessionEventType,
    StepEndData,
    ToolCallData,
    ToolResultData,
    ToolStartData,
    TurnEndData,
    TurnEndReason,
    int_field,
)
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.intelligence.contracts.types import TextBlock, ToolResultMessage
from universal_agent.agent.kernel.exceptions.errors import ErrorCode, SessionError

TOOL_NOT_STARTED = "TOOL_NOT_STARTED"
TOOL_OUTCOME_UNKNOWN = "TOOL_OUTCOME_UNKNOWN"


@dataclass(frozen=True, slots=True)
class RepairAction:
    type: SessionEventType
    data: dict[str, Any]
    note: str


def plan_repair(events: Sequence[SessionEvent]) -> list[RepairAction]:
    open_turn: int | None = None
    open_step: tuple[int, int] | None = None
    calls: dict[str, tuple[int, int]] = {}
    started: set[str] = set()
    resolved: set[str] = set()

    for event in events:
        if event.type is SessionEventType.TURN_START:
            open_turn = int_field(event.data, "turn")
            open_step = None
        elif event.type is SessionEventType.TURN_END:
            open_turn = None
            open_step = None
        elif event.type is SessionEventType.STEP_START:
            open_step = (int_field(event.data, "turn"), int_field(event.data, "step"))
        elif event.type is SessionEventType.STEP_END:
            open_step = None
        elif event.type is SessionEventType.TOOL_CALL:
            call = _parse(ToolCallData, event)
            calls[call.tool_call_id] = (call.turn, call.step)
        elif event.type is SessionEventType.TOOL_START:
            started.add(_parse(ToolStartData, event).tool_call_id)
        elif event.type is SessionEventType.TOOL_RESULT:
            message = event.message()
            if isinstance(message, ToolResultMessage):
                resolved.add(message.tool_call_id)

    actions: list[RepairAction] = []
    for call_id, (turn, step) in calls.items():
        if call_id in resolved:
            continue
        code = TOOL_OUTCOME_UNKNOWN if call_id in started else TOOL_NOT_STARTED
        text = _synthetic_result_text(code)
        message = ToolResultMessage(
            tool_call_id=call_id, content=[TextBlock(text=text)], is_error=True
        )
        payload = ToolResultData(message=message, code=code).model_dump(
            mode="json", exclude_none=True
        )
        actions.append(
            RepairAction(
                type=SessionEventType.TOOL_RESULT,
                data=payload,
                note=f"tool call {call_id} (turn {turn}, step {step}) has no result ({code})",
            )
        )

    if open_step is not None:
        actions.append(
            RepairAction(
                type=SessionEventType.STEP_END,
                data=StepEndData(
                    turn=open_step[0], step=open_step[1], finish="interrupted"
                ).model_dump(),
                note=f"step {open_step[1]} of turn {open_step[0]} left open",
            )
        )

    if open_turn is not None:
        actions.append(
            RepairAction(
                type=SessionEventType.TURN_END,
                data=TurnEndData(turn=open_turn, reason=TurnEndReason.INTERRUPTED).model_dump(
                    mode="json"
                ),
                note=f"turn {open_turn} left open",
            )
        )

    return actions


async def repair(log: SessionLog) -> list[SessionEvent]:
    """就地修复并落盘。幂等：修好的日志再跑一次不会产生任何事件。"""
    actions = plan_repair(log.events)
    if not actions:
        return []
    appended = [log.append(action.type, action.data) for action in actions]
    await log.flush(durable=True)
    return appended


def _synthetic_result_text(code: str) -> str:
    if code == TOOL_NOT_STARTED:
        return (
            "Tool did not start: the runtime stopped before dispatching this call, "
            "so it produced no side effects. Safe to retry."
        )
    return (
        "Tool outcome unknown: the runtime stopped after dispatch but before recording a result. "
        "The call may have produced side effects. Verify the actual state before retrying."
    )


def _parse(model: type[Any], event: SessionEvent) -> Any:
    try:
        return model.model_validate(event.data)
    except ValidationError as exc:
        raise SessionError(
            f"invalid {event.type} payload at seq {event.seq}: {exc}",
            code=ErrorCode.SESSION_CORRUPT,
            details={"seq": event.seq},
        ) from exc
