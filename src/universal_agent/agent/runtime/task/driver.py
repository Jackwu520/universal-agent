"""持续任务驱动的**纯逻辑**：从会话事件流判定"这个目标现在该不该继续跑、怎么收敛"。

这里没有 asyncio、没有文件、没有模型调用：输入只有事件序列，输出是"下一步做什么"。
真正写日志、跑 turn 的部分在装配层（`platform/bootstrap/persistent.py`），它必须
在会话独占锁里执行——否则同一任务会被两个执行者同时驱动（重复 seq / 双写日志）。

复用的是既有那一套，不另起炉灶：

- **目标**：`kernel.goal.Goal` 的相位（active/paused/blocked/complete）、`revision`
  （CAS）、`rounds_started/max_rounds`（轮次预算）、`blocker`（阻塞原因）；
- **事件**：一切状态都从 `SessionLog` 事件推导（`goal/change`、`turn/*`、`tool/*`），
  不另存任务库、不与日志竞争事实源；
- **轮次**：一轮 = 一个 turn，`turn/start.task_id` 钉成目标 id（`g<seq>`），于是
  `evidence_for_task(events, goal_id)` 这条既有证据链可以直接引用；
- **修复语义**：`TOOL_NOT_STARTED` / `TOOL_OUTCOME_UNKNOWN` 决定恢复时能不能重试。

收敛规则（"任务只有在结果达到目标时才判定完成"）：

1. 完成只认日志里的 `goal/change`（phase=complete）+ 结构验证：完成事件必须落在
   一个以 `completed` 收尾的 turn 里，且带 `task_id` 时必须等于本目标 id。模型
   在回复里说"做完了"不改变任何状态。
2. 模型结束 turn 但目标仍是 active：由装配层挂的 `agent/turn-stopping` 钩子先
   NUDGE 一次（提醒它 complete / block / 继续），仍停止则本轮以 `blocked` 收尾，
   这里把它落成目标 blocked + 明确原因，绝不消耗轮次空转到上限。
3. 权限被拒、执行出错、超时、步数预算用尽、轮次上限用尽 → 一律 blocked 并把
   原因写进 `blocker`，不再自动续跑。
4. 用户取消（`aborted + cancel_cause=user`）→ 暂停（paused），可恢复。
5. 服务关闭导致的取消（`disposed`）→ **不改目标状态**，下次启动继续。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from universal_agent.agent.context.session.events import (
    SessionEvent,
    SessionEventType,
    TurnEndReason,
    int_field,
)
from universal_agent.agent.context.session.goal import fold_goal
from universal_agent.agent.context.session.repair import (
    TOOL_NOT_STARTED,
    TOOL_OUTCOME_UNKNOWN,
)
from universal_agent.agent.intelligence.contracts.types import TextBlock, ToolResultMessage
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.goal import Goal, GoalError, GoalPhase

DRIVER_INBOX_SOURCE = "driver"

_NOTICE_CLIP = 160


class TaskStatus(StrEnum):
    """一次扫描后的任务相位判定。"""

    NO_GOAL = "no_goal"
    ACTIVE = "active"
    PAUSED = "paused"
    BLOCKED = "blocked"
    COMPLETE = "complete"
    EXHAUSTED = "exhausted"
    NEEDS_REPAIR = "needs_repair"


@dataclass(frozen=True, slots=True)
class CompletionCheck:
    verified: bool
    reason: str


@dataclass(frozen=True, slots=True)
class TaskAssessment:
    status: TaskStatus
    goal: Goal | None = None
    goal_id: str | None = None
    round_no: int = 0
    max_rounds: int = 0
    reason: str | None = None
    completion: CompletionCheck | None = None

    @property
    def drivable(self) -> bool:
        return self.status in (TaskStatus.ACTIVE, TaskStatus.NEEDS_REPAIR)


class RoundDisposition(StrEnum):
    CONTINUE = "continue"
    BLOCK = "block"
    PAUSE = "pause"
    COMPLETE = "complete"
    COMPLETE_UNVERIFIED = "complete_unverified"
    WAIT_PAUSED = "wait_paused"
    WAIT_BLOCKED = "wait_blocked"
    CLEARED = "cleared"
    NO_TRANSITION = "no_transition"
    NO_TURN = "no_turn"


@dataclass(frozen=True, slots=True)
class RoundFollowUp:
    disposition: RoundDisposition
    reason: str | None = None
    notice: str | None = None
    verification: CompletionCheck | None = None


@dataclass(frozen=True, slots=True)
class RecoveryNote:
    code: str
    tool: str
    arguments: str


def _clip(text: str, limit: int = _NOTICE_CLIP) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _turn_end_of(events: Sequence[SessionEvent], turn: int) -> SessionEvent | None:
    for event in reversed(events):
        if event.type is SessionEventType.TURN_END and int_field(event.data, "turn", -1) == turn:
            return event
    return None


def _open_turn(events: Sequence[SessionEvent]) -> int | None:
    open_turn: int | None = None
    for event in events:
        if event.type is SessionEventType.TURN_START:
            open_turn = int_field(event.data, "turn")
        elif event.type is SessionEventType.TURN_END:
            open_turn = None
    return open_turn


def verify_completion(events: Sequence[SessionEvent], goal: Goal) -> CompletionCheck:
    """结构验证：`complete` 是持久化的事实，不是模型的一句话。

    三条：完成事件存在；它归属的 turn 以 `completed` 收尾；若那个 turn 带了
    `task_id`，必须是本目标（防止"给 A 目标收尾的 turn 顺手把 B 标完成"）。
    """
    completion: SessionEvent | None = None
    for event in events:
        if event.type is not SessionEventType.GOAL_CHANGE:
            continue
        raw = event.data.get("goal")
        if not isinstance(raw, dict):
            continue
        if raw.get("id") == goal.id and raw.get("phase") == GoalPhase.COMPLETE.value:
            completion = event
    if completion is None:
        return CompletionCheck(False, "目标状态为 complete，但日志里找不到对应的 complete 变更")

    start_event: SessionEvent | None = None
    for event in events:
        if event.seq > completion.seq:
            break
        if event.type is SessionEventType.TURN_START:
            start_event = event
    if start_event is None:
        return CompletionCheck(False, "完成事件没有归属的 turn")
    turn = int_field(start_event.data, "turn")
    task_id = start_event.data.get("task_id")
    if task_id is not None and task_id != goal.id:
        return CompletionCheck(False, f"完成事件落在另一个任务（{task_id}）的 turn 里")
    end_event = _turn_end_of(events, turn)
    if end_event is None:
        return CompletionCheck(False, f"完成事件所在的 turn {turn} 尚未收尾")
    reason = end_event.data.get("reason")
    if reason != TurnEndReason.COMPLETED.value:
        return CompletionCheck(
            False, f"完成事件所在的 turn {turn} 以 {reason} 结束，不是 completed"
        )
    return CompletionCheck(True, f"目标在 turn {turn} 内标记完成且该轮正常收尾")


def assess_task(events: Sequence[SessionEvent]) -> TaskAssessment:
    """判定一个会话当前的目标相位。"""
    goal = fold_goal(events)
    if goal is None:
        return TaskAssessment(TaskStatus.NO_GOAL)

    def base(status: TaskStatus) -> TaskAssessment:
        return TaskAssessment(
            status=status,
            goal=goal,
            goal_id=goal.id,
            round_no=goal.rounds_started,
            max_rounds=goal.max_rounds,
        )

    if goal.phase is GoalPhase.COMPLETE:
        check = verify_completion(events, goal)
        assessment = base(TaskStatus.COMPLETE)
        return TaskAssessment(
            status=assessment.status,
            goal=goal,
            goal_id=goal.id,
            round_no=goal.rounds_started,
            max_rounds=goal.max_rounds,
            reason=check.reason,
            completion=check,
        )
    if goal.phase is GoalPhase.PAUSED:
        return base(TaskStatus.PAUSED)
    if goal.phase is GoalPhase.BLOCKED:
        assessment = base(TaskStatus.BLOCKED)
        return TaskAssessment(
            status=assessment.status,
            goal=goal,
            goal_id=goal.id,
            round_no=goal.rounds_started,
            max_rounds=goal.max_rounds,
            reason=goal.blocker,
        )
    if _open_turn(events) is not None:
        return base(TaskStatus.NEEDS_REPAIR)
    if goal.rounds_started >= goal.max_rounds:
        assessment = base(TaskStatus.EXHAUSTED)
        return TaskAssessment(
            status=assessment.status,
            goal=goal,
            goal_id=goal.id,
            round_no=goal.rounds_started,
            max_rounds=goal.max_rounds,
            reason=f"已达到最大轮次上限（{goal.max_rounds} 轮）",
        )
    return base(TaskStatus.ACTIVE)


def begin_round(goal: Goal, *, now: str) -> Goal:
    """开新一轮：`rounds_started + 1` 并推进 revision（CAS）。

    在发指令**之前**落盘。崩在轮中途时这个计数已经生效——预算不会因为反复崩溃
    而变成无限；重启后的下一轮编号也对得上日志。
    """
    if goal.phase is not GoalPhase.ACTIVE:
        raise GoalError(f"只有 active 的目标能开新轮，当前是 {goal.phase}。")
    if goal.rounds_started >= goal.max_rounds:
        raise GoalError(f"已达到最大轮次上限（{goal.max_rounds} 轮）。")
    return goal.model_copy(
        update={
            "rounds_started": goal.rounds_started + 1,
            "revision": goal.revision + 1,
            "updated_at": now,
        }
    )


def recovery_notes(events: Sequence[SessionEvent]) -> tuple[RecoveryNote, ...]:
    """最近一次被中断（repair 收尾为 interrupted）的 turn 里，未定论的工具调用。"""
    interrupted_turn: int | None = None
    for event in reversed(events):
        if event.type is SessionEventType.TURN_END:
            reason = event.data.get("reason")
            if reason == TurnEndReason.INTERRUPTED.value:
                interrupted_turn = int_field(event.data, "turn", -1)
                break
            # 只要最后一段 turn 是正常收尾的，更早的中断已不是"本轮恢复"要处理的现场
            break
    if interrupted_turn is None or interrupted_turn < 0:
        return ()

    calls: dict[str, tuple[str, dict[str, Any], int]] = {}
    for event in events:
        if event.type is not SessionEventType.TOOL_CALL:
            continue
        cid = event.data.get("tool_call_id")
        name = event.data.get("name")
        raw_args = event.data.get("arguments")
        if isinstance(cid, str) and isinstance(name, str) and isinstance(raw_args, dict):
            calls[cid] = (name, raw_args, int_field(event.data, "turn", -1))

    # 修复事件本身不带 turn 字段：靠 tool_call_id 找回原调用，再用原调用的 turn 判断。
    results: dict[str, str] = {}
    for event in events:
        if event.type is not SessionEventType.TOOL_RESULT:
            continue
        code = event.data.get("code")
        if code not in (TOOL_OUTCOME_UNKNOWN, TOOL_NOT_STARTED):
            continue
        try:
            message = event.message()
        except Exception:
            continue
        if not isinstance(message, ToolResultMessage):
            continue
        info = calls.get(message.tool_call_id)
        if info is None or info[2] != interrupted_turn:
            continue
        results[message.tool_call_id] = str(code)

    notes: list[RecoveryNote] = []
    for cid, code in results.items():
        tool_name, tool_args, _ = calls[cid]
        payload = json.dumps(tool_args, sort_keys=True, ensure_ascii=False, default=str)
        if len(payload) > 200:
            payload = payload[:199] + "…"
        notes.append(RecoveryNote(code=code, tool=tool_name, arguments=payload))
    return tuple(notes)


def build_round_instruction(
    goal: Goal,
    *,
    round_no: int,
    max_rounds: int,
    recovery: Sequence[RecoveryNote] = (),
) -> str:
    """后台续跑指令（以 `developer` 消息落盘，source=driver）。

    不是"用户刚说了什么"：措辞、来源与 `_admit` 的可信白名单共同保证它不会被当成
    用户新消息，也不会被经验子系统当作用户原话引用。
    """
    lines = [
        f"后台任务驱动：继续推进当前目标（第 {round_no}/{max_rounds} 轮）。",
        f"目标（id={goal.id}，revision={goal.revision}）：{_clip(goal.objective, 800)}",
        "要求：",
        "1. 先看已有对话和工具结果，确认真实进展，不要重复已经完成的操作或副作用。",
        "2. 继续做尚未完成的部分；每一步以实际证据为准，不要凭印象宣称完成。",
        '3. 只有确认目标真正达成后，才调用 update_goal(action="complete", '
        "revision=当前 revision) 结束目标。",
        "4. 如果卡在无法自行解决的外部条件（缺少权限、需要用户决定、外部失败），"
        '调用 update_goal(action="block", reason="…", revision=当前 revision)，'
        "把原因说清楚。",
        '5. 如果目标已不再适用，调用 update_goal(action="clear", revision=当前 revision)。',
    ]
    if recovery:
        lines.append("")
        lines.append("上次运行异常退出，以下调用的结果必须按标注处理：")
        for note in recovery:
            if note.code == TOOL_OUTCOME_UNKNOWN:
                lines.append(
                    f"- 工具 `{note.tool}` 参数 {note.arguments}：结果未知（TOOL_OUTCOME_UNKNOWN），"
                    "可能已产生副作用。重试同一调用前必须先核实外部实际状态；"
                    "不要未经确认就重复执行。"
                )
            else:
                lines.append(
                    f"- 工具 `{note.tool}` 参数 {note.arguments}：未开始执行（TOOL_NOT_STARTED），"
                    "没有副作用，可以重试。"
                )
    return "\n".join(lines)


def _tool_result_code(event: SessionEvent) -> str | None:
    code = event.data.get("code")
    return code if isinstance(code, str) else None


def _tool_result_text(event: SessionEvent) -> str:
    try:
        message = event.message()
    except Exception:
        return ""
    if not isinstance(message, ToolResultMessage):
        return ""
    parts = [block.text for block in message.content if isinstance(block, TextBlock)]
    return " ".join(parts)


def _error_of(event: SessionEvent) -> tuple[str, str]:
    raw = event.data.get("error")
    if not isinstance(raw, dict):
        return "", ""
    code = raw.get("code")
    message = raw.get("message")
    return (str(code) if code is not None else "", str(message) if message is not None else "")


def decide_after_round(
    events: Sequence[SessionEvent],
    *,
    round_start_seq: int,
    goal_id: str,
) -> RoundFollowUp:
    """一轮跑完后：目标该继续、暂停、阻塞，还是算完成？"""
    start_index: int | None = None
    for index, event in enumerate(events):
        if event.seq <= round_start_seq:
            continue
        if event.type is SessionEventType.TURN_START:
            start_index = index
            break
    if start_index is None:
        return RoundFollowUp(RoundDisposition.NO_TURN, reason="轮次开始后没有产生 turn")

    start_event = events[start_index]
    if start_event.data.get("task_id") != goal_id:
        return RoundFollowUp(RoundDisposition.NO_TURN, reason="本轮 turn 未绑定到目标任务")
    turn = int_field(start_event.data, "turn")
    end_index: int | None = None
    for index in range(start_index, len(events)):
        event = events[index]
        if event.type is SessionEventType.TURN_END and int_field(event.data, "turn", -1) == turn:
            end_index = index
            break
    if end_index is None:
        return RoundFollowUp(
            RoundDisposition.NO_TRANSITION, reason="本轮 turn 尚未收尾（等待修复）"
        )
    turn_events = events[start_index : end_index + 1]
    end_event = events[end_index]

    goal = fold_goal(events)
    if goal is None or goal.id != goal_id:
        return RoundFollowUp(RoundDisposition.CLEARED, reason="目标已被清除或替换")

    if goal.phase is GoalPhase.COMPLETE:
        check = verify_completion(events, goal)
        if check.verified:
            return RoundFollowUp(
                RoundDisposition.COMPLETE,
                reason=check.reason,
                notice=f"后台任务已完成：{_clip(goal.objective)}",
                verification=check,
            )
        return RoundFollowUp(
            RoundDisposition.COMPLETE_UNVERIFIED,
            reason=check.reason,
            notice=f"目标已标记完成但结果验证未通过：{check.reason}",
            verification=check,
        )
    if goal.phase is GoalPhase.PAUSED:
        return RoundFollowUp(
            RoundDisposition.WAIT_PAUSED,
            reason="目标处于暂停状态",
            notice=f"后台任务已暂停：{_clip(goal.objective)}",
        )
    if goal.phase is GoalPhase.BLOCKED:
        return RoundFollowUp(
            RoundDisposition.WAIT_BLOCKED,
            reason=goal.blocker,
            notice=f"后台任务已阻塞：{goal.blocker or '未说明原因'}",
        )

    raw_reason = end_event.data.get("reason")
    try:
        end_reason = TurnEndReason(str(raw_reason))
    except ValueError:
        end_reason = TurnEndReason.ERROR
    cancel_cause = end_event.data.get("cancel_cause")
    code, message = _error_of(end_event)

    if end_reason is TurnEndReason.ABORTED:
        if cancel_cause == "disposed":
            return RoundFollowUp(
                RoundDisposition.NO_TRANSITION, reason="服务关闭导致本轮中止，保留目标等待下次启动"
            )
        if cancel_cause == "user":
            return RoundFollowUp(
                RoundDisposition.PAUSE,
                reason="用户取消",
                notice="后台任务已暂停（用户取消）",
            )
        return RoundFollowUp(
            RoundDisposition.BLOCK,
            reason=_clip(f"执行被中止（{cancel_cause or 'unknown'}）"),
            notice=f"后台任务已阻塞：执行被中止（{cancel_cause or 'unknown'}）",
        )

    if end_reason is TurnEndReason.BLOCKED:
        tool_calls_so_far = sum(
            1 for event in turn_events if event.type is SessionEventType.TOOL_CALL
        )
        # 收尾钩子叫停（TURN_STOPPED）或步数预算用尽，且本轮确实做了事：
        # 这是"这一轮还没收敛"，下一轮拿新预算继续（由 max_rounds 封顶）。
        if code == ErrorCode.TURN_STOPPED and tool_calls_so_far > 0:
            pass
        elif (
            code == ErrorCode.UNKNOWN
            and "step budget exhausted" in message
            and tool_calls_so_far > 0
        ):
            pass
        else:
            detail = message or code or "未知原因"
            if code == ErrorCode.TURN_TIMEOUT:
                detail = f"执行超时（{detail}）"
            elif code == ErrorCode.TURN_STOPPED:
                detail = _clip(message or "目标未标记完成，模型停止推进")
            reason = _clip(f"本轮未完成：{detail}")
            return RoundFollowUp(
                RoundDisposition.BLOCK,
                reason=reason,
                notice=f"后台任务已阻塞：{reason}",
            )

    elif end_reason is TurnEndReason.ERROR:
        detail = f"{code}: {message}" if code else (message or "未知错误")
        reason = _clip(f"执行失败：{detail}")
        return RoundFollowUp(
            RoundDisposition.BLOCK,
            reason=reason,
            notice=f"后台任务已阻塞：{reason}",
        )

    # completed / max_tokens / interrupted / forked：看本轮的实际产出与预算
    denied: SessionEvent | None = None
    for event in turn_events:
        if event.type is SessionEventType.TOOL_RESULT and _tool_result_code(event) == "TOOL_DENIED":
            denied = event
            break
    if denied is not None:
        detail = _tool_result_text(denied) or "工具调用未获批准"
        reason = _clip(f"需要授权或权限被拒绝：{detail}")
        return RoundFollowUp(
            RoundDisposition.BLOCK,
            reason=reason,
            notice=f"后台任务已阻塞（等待授权或调整权限）：{_clip(detail)}",
        )

    if goal.rounds_started >= goal.max_rounds:
        reason = f"已达到最大轮次上限（{goal.max_rounds} 轮）"
        return RoundFollowUp(
            RoundDisposition.BLOCK,
            reason=reason,
            notice=f"后台任务已阻塞：{reason}",
        )

    tool_calls = sum(1 for event in turn_events if event.type is SessionEventType.TOOL_CALL)
    if tool_calls == 0:
        if end_reason is TurnEndReason.MAX_TOKENS:
            reason = "本轮输出被截断，未推进目标也未标记完成"
        else:
            reason = "本轮模型结束但未调用工具，目标既未标记完成也未推进"
        return RoundFollowUp(
            RoundDisposition.BLOCK,
            reason=_clip(reason),
            notice=f"后台任务已阻塞：{reason}",
        )
    return RoundFollowUp(RoundDisposition.CONTINUE, reason=f"本轮推进了 {tool_calls} 次工具调用")


__all__ = [
    "DRIVER_INBOX_SOURCE",
    "CompletionCheck",
    "RecoveryNote",
    "RoundDisposition",
    "RoundFollowUp",
    "TaskAssessment",
    "TaskStatus",
    "assess_task",
    "begin_round",
    "build_round_instruction",
    "decide_after_round",
    "recovery_notes",
    "verify_completion",
]
