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
import logging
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
    message_payload,
)
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.intelligence.contracts.types import (
    SystemMessage,
    TextBlock,
    ToolResultMessage,
)
from universal_agent.agent.kernel.exceptions.errors import SessionError
from universal_agent.agent.kernel.types.execution import ToolExecution

TOOL_NOT_STARTED = "TOOL_NOT_STARTED"
TOOL_OUTCOME_UNKNOWN = "TOOL_OUTCOME_UNKNOWN"

_LOGGER = logging.getLogger(__name__)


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


def _call_info(event: SessionEvent) -> tuple[str, str, str, bool] | None:
    """解析 TOOL_CALL 事件为 `(call_id, name, signature, corrupt)`。

    损坏的 TOOL_CALL（缺字段/类型不对）不得让整轮 ERROR（P3-01）：先退回原始字段
    尽力识别，识别得出就标记 `corrupt=True` 由调用方保守视为未知并告警；连
    call_id/name 都读不到时只告警、返回 None（无法把它绑定到任何签名）。
    """
    try:
        call = ToolCallData.model_validate(event.data)
        return call.tool_call_id, call.name, call_signature(call.name, call.arguments), False
    except ValidationError as exc:
        raw = event.data if isinstance(event.data, Mapping) else {}
        call_id = raw.get("tool_call_id")
        name = raw.get("name")
        if isinstance(call_id, str) and call_id and isinstance(name, str) and name:
            arguments = raw.get("arguments")
            args = arguments if isinstance(arguments, Mapping) else {}
            _LOGGER.warning(
                "corrupt TOOL_CALL payload at seq %s (%s); treating %s as outcome unknown",
                event.seq,
                exc,
                name,
            )
            return call_id, name, call_signature(name, args), True
        _LOGGER.warning(
            "corrupt TOOL_CALL payload at seq %s cannot be identified (%s); "
            "cannot track its replay signature",
            event.seq,
            exc,
        )
        return None


class UncertainCallTracker:
    """`uncertain_tool_calls` 的增量版本（P3-01）。

    旧实现每次非只读工具调用都全量构建事件元组并扫描（`_replay_guard_for` 的
    `check`），长会话是 O(N) × 调用次数。事件只追加，所以这里只消费上次之后新增的
    事件，结论与全量扫描完全一致；事件被截断/重写时自动从头重算。
    """

    def __init__(self) -> None:
        self._calls: dict[str, tuple[str, str]] = {}
        self._uncertain: dict[str, str] = {}
        self._seen = 0

    def update(self, events: Sequence[SessionEvent]) -> dict[str, str]:
        """消费新增事件并返回当前"结果未知"结论的快照。"""
        if len(events) < self._seen:
            self._calls.clear()
            self._uncertain.clear()
            self._seen = 0
        for event in events[self._seen :]:
            self._apply(event)
        self._seen = len(events)
        return dict(self._uncertain)

    def _apply(self, event: SessionEvent) -> None:
        if event.type is SessionEventType.TOOL_CALL:
            info = _call_info(event)
            if info is None:
                return
            call_id, name, sig, corrupt = info
            self._calls[call_id] = (name, sig)
            if corrupt:
                # 损坏的调用载荷无法确认它是否执行过：保守先按"结果未知"标记，
                # 之后若有同一签名的明确已执行结果（execution=executed）再解除。
                self._uncertain[sig] = name
            return
        if event.type is not SessionEventType.TOOL_RESULT:
            return
        try:
            message = event.message()
        except SessionError:
            # 结果载荷损坏：无法确认是否已执行，保守视为结果未知并告警（P3-01）。
            raw_call_id = _raw_result_call_id(event)
            if raw_call_id is not None and raw_call_id in self._calls:
                name, sig = self._calls[raw_call_id]
                self._uncertain[sig] = name
                _LOGGER.warning(
                    "corrupt TOOL_RESULT payload at seq %s; treating %s as outcome unknown",
                    event.seq,
                    name,
                )
            return
        if not isinstance(message, ToolResultMessage):
            return
        call = self._calls.get(message.tool_call_id)
        if call is None:
            return
        name, sig = call
        code = event.data.get("code")
        execution = _execution_of(event.data.get("execution"))
        if code == TOOL_OUTCOME_UNKNOWN or execution is ToolExecution.UNKNOWN:
            self._uncertain[sig] = name
        elif execution is ToolExecution.EXECUTED:
            self._uncertain.pop(sig, None)
        elif execution is not None:
            # NOT_EXECUTED / PARTIAL：不能证明旧的副作用已结束，保守保持守卫。
            return
        elif code in (None, "", "OK"):
            # 旧日志（无 execution 字段）：只有明确成功才算明确结果。
            self._uncertain.pop(sig, None)


def _raw_result_call_id(event: SessionEvent) -> str | None:
    """从损坏的 TOOL_RESULT 载荷里尽力读出 `tool_call_id`（读不到返回 None）。"""
    raw = event.data if isinstance(event.data, Mapping) else {}
    message = raw.get("message")
    if isinstance(message, Mapping):
        call_id = message.get("tool_call_id")
        if isinstance(call_id, str) and call_id:
            return call_id
    call_id = raw.get("tool_call_id")
    return call_id if isinstance(call_id, str) and call_id else None


def uncertain_tool_calls(events: Sequence[SessionEvent]) -> dict[str, str]:
    """仍然"结果未知"的调用签名 → 工具名。

    不确定性有两个来源：崩溃修复补写的 `TOOL_OUTCOME_UNKNOWN`（进程在工具 dispatch
    之后、结果落盘之前死掉），以及任何 `execution=unknown` 的结果；另外损坏的
    TOOL_CALL 载荷无法确认是否执行过，也保守视为未知并告警（P3-01）。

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
    return UncertainCallTracker().update(events)


@dataclass(frozen=True, slots=True)
class RepairAction:
    type: SessionEventType
    data: dict[str, Any]
    note: str


_APPROVAL_WAIT_AUDIT = (
    "中断发生在审批等待：审批请求与后续裁决记录原样保留，授权未被恢复或默许；"
    "恢复时必须重新核验有效期/版本/规则版本，由用户显式裁决。"
)


def _pending_approval_calls(events: Sequence[SessionEvent]) -> list[str]:
    """找出仍停在 APPROVAL_ASKED、没有 APPROVAL_DECIDED 的工具调用（P0 审计用）。"""
    asked: list[str] = []
    decided: set[str] = set()
    for event in events:
        call_id = event.data.get("tool_call_id")
        if not isinstance(call_id, str) or not call_id:
            continue
        if event.type is SessionEventType.APPROVAL_ASKED:
            if call_id not in asked:
                asked.append(call_id)
        elif event.type is SessionEventType.APPROVAL_DECIDED:
            decided.add(call_id)
    return [call_id for call_id in asked if call_id not in decided]


def _approval_wait_audit_action(events: Sequence[SessionEvent]) -> RepairAction | None:
    """补一条只读审计事件；不写 APPROVAL_DECIDED，不消费/恢复任何授权。"""
    pending = _pending_approval_calls(events)
    if not pending:
        return None
    text = f"{_APPROVAL_WAIT_AUDIT} 待裁决调用：{', '.join(sorted(pending))}"
    for event in events:
        raw = event.data.get("message")
        if event.type is SessionEventType.SYSTEM_MESSAGE and isinstance(raw, dict):
            content = raw.get("content")
            if isinstance(content, list) and any(
                isinstance(block, dict) and block.get("text") == text for block in content
            ):
                return None
    return RepairAction(
        type=SessionEventType.SYSTEM_MESSAGE,
        data={"message": message_payload(SystemMessage(content=[TextBlock(text=text)]))},
        note="approval wait interrupted; audit preserved, authorization not resumed",
    )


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
            identity = _call_identity(event)
            if identity is not None:
                call_id, turn, step = identity
                calls[call_id] = (turn, step)
        elif event.type is SessionEventType.TOOL_START:
            try:
                started.add(ToolStartData.model_validate(event.data).tool_call_id)
            except ValidationError as exc:
                raw = event.data if isinstance(event.data, Mapping) else {}
                raw_id = raw.get("tool_call_id")
                if isinstance(raw_id, str) and raw_id:
                    _LOGGER.warning(
                        "corrupt TOOL_START payload at seq %s (%s); "
                        "conservatively treating %s as started",
                        event.seq,
                        exc,
                        raw_id,
                    )
                    started.add(raw_id)
                else:
                    _LOGGER.warning(
                        "corrupt TOOL_START payload at seq %s cannot be identified (%s)",
                        event.seq,
                        exc,
                    )
        elif event.type is SessionEventType.TOOL_RESULT:
            try:
                message = event.message()
            except SessionError:
                # 结果载荷损坏：保守当作没拿到明确结果（下面对未决调用补写 unknown）。
                continue
            if isinstance(message, ToolResultMessage):
                resolved.add(message.tool_call_id)

    actions: list[RepairAction] = []
    approval_audit = _approval_wait_audit_action(events)
    if approval_audit is not None:
        actions.append(approval_audit)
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


def _call_identity(event: SessionEvent) -> tuple[str, int, int] | None:
    """解析 TOOL_CALL 的 `(call_id, turn, step)`；损坏时退回原始字段并告警。

    修复路径同样不能让一条损坏事件把整次恢复打回 SESSION_CORRUPT（P3-01）：
    能读出 call_id/turn/step 就继续按它补写结果，读不出就告警跳过该条。
    """
    try:
        call = ToolCallData.model_validate(event.data)
        return call.tool_call_id, call.turn, call.step
    except ValidationError as exc:
        raw = event.data if isinstance(event.data, Mapping) else {}
        call_id = raw.get("tool_call_id")
        turn = raw.get("turn")
        step = raw.get("step")
        if (
            isinstance(call_id, str)
            and call_id
            and isinstance(turn, int)
            and not isinstance(turn, bool)
            and isinstance(step, int)
            and not isinstance(step, bool)
        ):
            _LOGGER.warning(
                "corrupt TOOL_CALL payload at seq %s (%s); repairing call %s conservatively",
                event.seq,
                exc,
                call_id,
            )
            return call_id, turn, step
        _LOGGER.warning(
            "corrupt TOOL_CALL payload at seq %s cannot be repaired (%s)", event.seq, exc
        )
        return None
