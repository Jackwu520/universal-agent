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
from universal_agent.agent.kernel.types.execution import ToolExecution

TOOL_NOT_STARTED = "TOOL_NOT_STARTED"
TOOL_OUTCOME_UNKNOWN = "TOOL_OUTCOME_UNKNOWN"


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


def _execution_of(raw: Any) -> ToolExecution | None:
    """从事件载荷读执行状态；旧日志没有该字段时返回 None（走保守回退）。"""
    if raw is None:
        return None
    try:
        return ToolExecution(raw)
    except ValueError:
        return None


def uncertain_tool_calls(events: Sequence[SessionEvent]) -> dict[str, str]:
    """仍然"结果未知"的调用签名 → 工具名。

    不确定性有两个来源：崩溃修复补写的 `TOOL_OUTCOME_UNKNOWN`（进程在工具 dispatch
    之后、结果落盘之前死掉），以及任何 `execution=unknown` 的结果。

    解除条件：之后**同一个签名**获得了一条**明确已执行**的结果（`execution=executed`，
    或旧日志里无错误码的成功结果）。以下都不能解除守卫：

    - 未执行（`not_executed`：参数非法、策略/审批拒绝、pre-execute 拒绝等）——
      它只证明这一次没跑，不证明旧的那次副作用已经结束；
    - 部分执行（`partial`：工具抛异常 / 超时）与结果未知（`unknown`）——副作用范围
      无法确定，保守保持守卫；
    - 旧日志里的错误码结果（含 `TOOL_FAILED` / `TOOL_TIMEOUT`）——没有执行状态时
      无法区分"执行前失败"和"执行后失败"，一律保守处理。

    全部从事件流推导，不额外落盘——重启后结论不变。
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
        execution = _execution_of(event.data.get("execution"))
        if code == TOOL_OUTCOME_UNKNOWN or execution is ToolExecution.UNKNOWN:
            uncertain[sig] = name
        elif execution is ToolExecution.EXECUTED:
            uncertain.pop(sig, None)
        elif execution is not None:
            # NOT_EXECUTED / PARTIAL：不能证明旧的副作用已结束，保守保持守卫。
            continue
        elif code in (None, "", "OK"):
            # 旧日志（无 execution 字段）：只有明确成功才算明确结果。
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
        execution = ToolExecution.UNKNOWN if call_id in started else ToolExecution.NOT_EXECUTED
        text = _synthetic_result_text(code)
        message = ToolResultMessage(
            tool_call_id=call_id, content=[TextBlock(text=text)], is_error=True
        )
        payload = ToolResultData(message=message, code=code, execution=execution).model_dump(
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
