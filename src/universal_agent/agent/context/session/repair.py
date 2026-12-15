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

import json
from collections.abc import Mapping, Sequence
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

# 这些错误码说明"这次调用在真正 dispatch 给工具之前就被挡下了"（无此工具、参数非法、
# 策略/审批/钩子拒绝、崩溃修复标记未开始），它不能证明旧的那次未知调用已经结束。
# 若拿它解除未知签名，一次被拒绝的重试就会把守卫清掉，下一次同参数的调用会被直接
# 放行——那正是"不确定副作用禁止盲目重复"要防的事。
_UNEXECUTED_RESULT_CODES: frozenset[str] = frozenset(
    {
        TOOL_NOT_STARTED,
        str(ErrorCode.TOOL_NOT_FOUND),
        str(ErrorCode.TOOL_INVALID_ARGUMENTS),
        str(ErrorCode.TOOL_DENIED),
    }
)


def call_signature(name: str, arguments: Mapping[str, Any]) -> str:
    """一次工具调用的指纹：工具名 + 规范化后的参数 JSON。

    为什么不用 `tool_call_id`：重启后 `call_id` 是新的（`new_call_id`），而"模型又在
    请求同一个副作用"这件事只有参数能认出来。排序键 + 紧凑分隔符让同一份参数
    （不管字典键顺序）得到同一个签名。
    """
    try:
        payload = json.dumps(
            arguments,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        payload = repr(dict(arguments))
    return f"{name}:{payload}"


def uncertain_tool_calls(events: Sequence[SessionEvent]) -> dict[str, str]:
    """仍然"结果未知"的调用签名 → 工具名。

    只认修复事件写下的 `TOOL_OUTCOME_UNKNOWN`：那是"进程在工具 dispatch 之后、
    结果落盘之前死掉"的唯一可靠标记。`TOOL_NOT_STARTED` 没有副作用，不算。

    解除条件：之后**同一个签名**获得了一条明确结果（成功或真正执行后的失败）。
    于是"未知 → 用户批准后重试成功"会把签名移出集合，而"未知之后模型换了个参数"
    不受影响；被审批/参数校验挡下的重试（`_UNEXECUTED_RESULT_CODES`）不算结果，
    守卫保持。全部从事件流推导，不额外落盘——重启后结论不变。
    """
    calls: dict[str, tuple[str, str]] = {}
    uncertain: dict[str, str] = {}
    for event in events:
        if event.type is SessionEventType.TOOL_CALL:
            call = _parse(ToolCallData, event)
            calls[call.tool_call_id] = (call.name, call_signature(call.name, call.arguments))
            continue
        if event.type is not SessionEventType.TOOL_RESULT:
            continue
        try:
            message = event.message()
        except SessionError:
            continue
        if not isinstance(message, ToolResultMessage):
            continue
        info = calls.get(message.tool_call_id)
        if info is None:
            continue
        name, sig = info
        code = event.data.get("code")
        if code == TOOL_OUTCOME_UNKNOWN:
            uncertain[sig] = name
        elif code not in _UNEXECUTED_RESULT_CODES:
            uncertain.pop(sig, None)
    return uncertain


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
