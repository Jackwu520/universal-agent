"""FE-04 产品接口层的只读视图构造。

所有状态都从既有事实源推导（事件流、`assess_task`、`ApprovalBroker`、`MemoryStore`），
这里不维护第二份任务/审批/记忆状态，只负责把既有服务的结果拼成前端可消费的形状。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from universal_agent.agent.loop import AgentStatus
from universal_agent.interfaces.api.common import session_workspace
from universal_agent.interfaces.api.product_support import iso_ts, redact_value
from universal_agent.kernel.execution import ToolExecution
from universal_agent.kernel.task import TaskActor, TaskRunState, UnifiedTask, UnifiedTaskStatus
from universal_agent.kernel.text import clip_text
from universal_agent.memory.store import MemoryRecord
from universal_agent.session.events import SessionEvent, SessionEventType, event_message_text_parts
from universal_agent.session.evidence import TurnEvidence, evidence_in_session, turns_of_task
from universal_agent.session.log import SessionLog
from universal_agent.task.driver import (
    TaskAssessment,
    TaskStatus,
    assess_task,
    recovery_notes,
    verify_completion,
)
from universal_agent.task.service import (
    TERMINAL,
    can_pause_task,
    can_resume_task,
    current_step_failure,
)
from universal_agent.task.verification import shell_sandbox_of
from universal_agent.tool.definitions.delete import delete_command_hint
from universal_agent.tool.execution.changes import (
    APPLIED,
    DISCARDED,
    PENDING,
    REVERTED,
    ChangeJournal,
)

_CLIP = 400


def open_turn_no(events: Any) -> int | None:
    """最后一个尚未以 turn/end 收尾的 turn 编号（没有则 None）。"""
    open_turn: int | None = None
    for event in events:
        if event.type is SessionEventType.TURN_START:
            raw = event.data.get("turn")
            open_turn = raw if type(raw) is int and raw > 0 else None
        elif event.type is SessionEventType.TURN_END:
            open_turn = None
    return open_turn


def _event_ts(events: Any) -> str | None:
    if not events:
        return None
    ts = getattr(events[-1], "ts", None)
    if isinstance(ts, datetime):
        return ts.astimezone(UTC).isoformat(timespec="seconds")
    return str(ts) if ts is not None else None


def task_projection(
    log: Any, runtime: Any, assessment: TaskAssessment | None = None
) -> dict[str, Any]:
    """任务相位投影（`GET /sessions/{id}` 的 `task` 的完整形态）。"""
    workspace = session_workspace(log, runtime)
    current = assessment or assess_task(
        log.events, workspace=workspace, shell_sandbox=shell_sandbox_of(runtime)
    )
    goal = current.goal
    verification = goal.verification if goal is not None else None
    phase = str(goal.phase) if goal is not None else None
    vstate = str(verification.state) if verification is not None else None
    return {
        "status": str(current.status),
        "drivable": current.drivable,
        "reason": current.reason,
        "completion_verified": None if current.completion is None else current.completion.verified,
        "goal_id": current.goal_id,
        "phase": phase,
        "revision": goal.revision if goal is not None else None,
        "round_no": current.round_no,
        "max_rounds": current.max_rounds,
        "verification_state": vstate,
        "verification_source": str(verification.source) if verification is not None else None,
        "verification_reason": verification.reason if verification is not None else None,
        "evidence": list(verification.evidence) if verification is not None else [],
        "blocker": goal.blocker if goal is not None else None,
        # 可执行操作提示：与 `/tasks` 列表项的 actions 同名同义（运行态标志此处不含，
        # 需要精确控制时以 `/tasks/{session_id}` 为准）。
        "actions": {
            "pause": phase == "active",
            "resume": phase in ("paused", "blocked"),
            "clear": goal is not None,
            "cancel_turn": False,
            "cancel_driver": False,
            "confirm": bool(phase == "complete" and vstate in ("declared", "unverified")),
            "reverify": bool(phase == "complete" and vstate is not None and vstate != "verified"),
        },
    }


def recovery_view(
    log: Any, runtime: Any, assessment: TaskAssessment | None = None
) -> dict[str, Any]:
    """恢复诊断：中断原因、未定论工具调用、是否可继续/可重核验。"""
    workspace = session_workspace(log, runtime)
    current = assessment or assess_task(
        log.events, workspace=workspace, shell_sandbox=shell_sandbox_of(runtime)
    )
    notes = recovery_notes(log.events)
    goal = current.goal
    pending_turn = open_turn_no(log.events)
    phase = str(goal.phase) if goal is not None else None
    needs_repair = current.status is TaskStatus.NEEDS_REPAIR or pending_turn is not None
    if needs_repair:
        summary = f"上一轮（turn {pending_turn}）未收尾：需要修复后继续，不能假定其中工具调用已生效"
    elif notes:
        summary = f"上次运行被中断：{len(notes)} 个工具调用结果未定论，继续前需先核实实际状态"
    else:
        summary = ""
    return {
        "pending_turn": pending_turn,
        "needs_repair": needs_repair,
        "notes": [
            {
                "code": note.code,
                "tool": note.tool,
                "arguments": redact_value(note.arguments),
            }
            for note in notes
        ],
        "tool_outcome_unknown": sum(1 for note in notes if note.code == "TOOL_OUTCOME_UNKNOWN"),
        "tool_not_started": sum(1 for note in notes if note.code == "TOOL_NOT_STARTED"),
        "can_resume": bool(
            goal is not None and (current.drivable or phase in ("paused", "blocked"))
        ),
        "can_reverify": bool(
            goal is not None and phase == "complete" and current.status is TaskStatus.UNVERIFIED
        ),
        "message": summary,
    }


def _running(state: Any, session_id: str) -> bool:
    runners = getattr(state, "runners", {}) or {}
    if session_id in runners:
        return True
    cached = (getattr(state, "residents", {}) or {}).get(session_id)
    if cached is not None:
        try:
            if cached[1].status is AgentStatus.RUNNING:
                return True
        except Exception:
            pass
    return False


def _driver_inflight(state: Any, session_id: str) -> bool:
    driver = getattr(state, "driver", None)
    if driver is None:
        return False
    try:
        return session_id in driver.inflight
    except Exception:
        return False


def serialize_task(
    runtime: Any,
    state: Any,
    log: Any,
    *,
    assessment: TaskAssessment | None = None,
    pending_approvals: int | None = None,
) -> dict[str, Any]:
    """单个任务（会话）的聚合视图：全部字段来自既有服务/事件流。"""
    meta = log.meta
    sid = str(meta.session_id)
    workspace = session_workspace(log, runtime)
    current = assessment or assess_task(
        log.events, workspace=workspace, shell_sandbox=shell_sandbox_of(runtime)
    )
    goal = current.goal
    phase = str(goal.phase) if goal is not None else None
    verification = goal.verification if goal is not None else None
    broker = getattr(state, "broker", None)
    pending = (
        pending_approvals
        if pending_approvals is not None
        else (len(broker.pending(sid)) if broker is not None else 0)
    )
    running = _running(state, sid)
    driver_inflight = _driver_inflight(state, sid)
    open_turn = open_turn_no(log.events)
    created = meta.created
    created_iso = (
        created.astimezone(UTC).isoformat(timespec="seconds")
        if isinstance(created, datetime)
        else str(created)
    )
    updated = _event_ts(log.events) or created_iso
    can_pause = phase == "active"
    can_resume = phase in ("paused", "blocked")
    can_clear = goal is not None
    can_confirm = bool(
        goal is not None
        and phase == "complete"
        and verification is not None
        and str(verification.state) in ("declared", "unverified")
    )
    can_reverify = bool(
        goal is not None
        and phase == "complete"
        and verification is not None
        and str(verification.state) != "verified"
    )
    return {
        "session_id": sid,
        "title": meta.title,
        "cwd": meta.cwd,
        "parent_session": meta.parent_session,
        "created_at": created_iso,
        "updated_at": updated,
        "goal_id": current.goal_id,
        "objective": goal.objective if goal is not None else None,
        "phase": phase,
        "task_status": str(current.status),
        "drivable": current.drivable,
        "reason": current.reason,
        "round_no": current.round_no,
        "max_rounds": current.max_rounds,
        "rounds_started": goal.rounds_started if goal is not None else 0,
        "revision": goal.revision if goal is not None else None,
        "blocker": goal.blocker if goal is not None else None,
        "completion_verified": None if current.completion is None else current.completion.verified,
        "verification_state": str(verification.state) if verification is not None else None,
        "verification_source": str(verification.source) if verification is not None else None,
        "verification_reason": verification.reason if verification is not None else None,
        "pending_approvals": pending,
        "running": running,
        "driver_inflight": driver_inflight,
        "open_turn": open_turn,
        "actions": {
            "pause": can_pause,
            "resume": can_resume,
            "clear": can_clear,
            "cancel_turn": running,
            "cancel_driver": driver_inflight or can_pause,
            "confirm": can_confirm,
            "reverify": can_reverify,
        },
    }


def _state_text(value: Any) -> str:
    """四态字段缺省时统一显示 unknown（前后端契约一致）。"""
    if value is None:
        return "unknown"
    text = str(value)
    return text or "unknown"


def unified_task_actions(task: UnifiedTask, *, busy: bool = False) -> dict[str, bool]:
    """从 UnifiedTask 的四态派生动作：终态冻结，其余按业务相位给出。

    正式任务的裁决只看 task_id 对应的 UnifiedTask，不再看会话 Goal 相位。
    """
    status = task.status
    review = (
        not busy
        and not (task.verification and task.verification.verified)
        and (
            status is UnifiedTaskStatus.COMPLETED
            or (status is UnifiedTaskStatus.ACTIVE and task.run_state == TaskRunState.WAIT_VERIFY)
        )
    )
    return {
        "pause": can_pause_task(task),
        "resume": can_resume_task(task),
        "extend_rounds": status is UnifiedTaskStatus.PAUSED
        and not task.dispatch_pending
        and not busy,
        "cancel": status not in TERMINAL,
        "archive": status in ("completed", "cancelled"),
        "amend": status not in ("cancelled", "archived"),
        "verify": review,
        "confirm": review,
        "reverify": review and bool(task.brief.acceptance),
        # 兼容字段：统一任务不按会话轮次/驱动裁决。
        "clear": False,
        "cancel_turn": False,
        "cancel_driver": False,
    }


_TRACE_TURNS = 10
_TRACE_CALLS = 10
_CHANGE_CREATORS = ("write_file", "edit_file", "propose_patch")
_CHANGE_REFERENCES = ("apply_change", "revert_change")
_TRACE_TOOLS = (
    *_CHANGE_CREATORS,
    *_CHANGE_REFERENCES,
    "read_file",
    "list_dir",
    "glob",
    "grep",
    "shell",
)


def _trace_outcome(result: SessionEvent | None) -> str:
    if result is None:
        return "unmatched"
    execution = result.data.get("execution")
    if execution in (ToolExecution.NOT_EXECUTED, ToolExecution.PARTIAL):
        return str(execution)
    message = result.data.get("message")
    if execution != ToolExecution.EXECUTED or not isinstance(message, dict):
        return "unknown"
    error = message.get("is_error")
    code = result.data.get("code")
    if error is True:
        return "failed"
    return "success" if error is False and code in (None, "OK") else "unknown"


def _change_id(result: SessionEvent | None) -> str | None:
    value = result.tool_result_value() if result else None
    key = value.get("change_id") if value else None
    return key if isinstance(key, str) and key else None


def _refers_to(call: SessionEvent, result: SessionEvent, key: str) -> bool:
    args = result.data.get("arguments", call.data.get("arguments"))
    return (
        call.data.get("name") in _CHANGE_REFERENCES
        and call.data.get("danger") == "write"
        and isinstance(args, dict)
        and args.get("change_id") == key
    )


def _change_sources(
    events: Sequence[SessionEvent], history: Sequence[TurnEvidence], task_id: str
) -> dict[str, tuple[SessionEvent, SessionEvent]]:
    """全日志先计入所有声明；只有已严格配对、目标一致的引用才能抵消自己。"""
    claims = Counter(key for event in events if (key := _change_id(event)))
    sources = {}
    for turn in history:
        for call, result in turn.calls_with_results():
            key = _change_id(result)
            if not key or result is None:
                continue
            if _refers_to(call, result, key):
                claims[key] -= 1
            elif (
                turn.task_id == task_id
                and call.data.get("name") in _CHANGE_CREATORS
                and call.data.get("danger") == "write"
                and _trace_outcome(result) == "success"
            ):
                sources[key] = (call, result)
    return {key: pair for key, pair in sources.items() if claims[key] == 1}


def _source_status(
    journal: ChangeJournal,
    root: Path,
    sid: str,
    key: str,
    origin: SessionEvent,
    created: SessionEvent,
) -> str | None:
    """核对唯一来源与台账，读取失败与无法确认同样处理。"""
    try:
        entry = journal.get(key)
    except (OSError, ValueError):
        return None
    if (
        entry is None
        or entry.id != key
        or entry.session_id != sid
        or entry.tool != origin.data.get("name")
        or entry.workspace_root != str(root)
        or entry.status not in (PENDING, APPLIED, DISCARDED, REVERTED)
        or not isinstance(entry.path, str)
        or not entry.path
    ):
        return None
    if entry.tool == "propose_patch":
        if (created.tool_result_value() or {}).get("status") != PENDING:
            return None
    elif entry.status not in (APPLIED, REVERTED):
        return None
    # 历史关联只作词法全路径核对，不按今天的符号链接或项目文件重建历史。
    target = created.data.get("arguments", origin.data.get("arguments"))
    path = target.get("path") if isinstance(target, dict) else None
    rel = Path(entry.path)
    if (
        origin.data.get("target_args") != ["path"]
        or not isinstance(path, str)
        or not path
        or rel.anchor
        or ".." in rel.parts
        or not rel.parts
        or root / path != root / rel
    ):
        return None
    return entry.status


def _matches_reference(
    call: SessionEvent, result: SessionEvent, key: str, status: str, creator: SessionEvent
) -> bool:
    if not _refers_to(call, result, key):
        return False
    value = result.tool_result_value() or {}
    proposal = creator.data.get("name") == "propose_patch"
    if call.data.get("name") == "apply_change":
        # 应用成功后还可能再次撤销，但不能回到 pending 或被丢弃。
        return (
            proposal
            and value.get("applied") is True
            and value.get("status") == APPLIED
            and status in (APPLIED, REVERTED)
        )
    if value.get("status") != status:
        return False
    if status == DISCARDED:
        return proposal and value.get("discarded") is True and value.get("reverted") is False
    return status == REVERTED and value.get("reverted") is True and not value.get("discarded")


def serialize_execution_trace(
    task_id: str,
    session_id: str,
    log: SessionLog,
    journal: ChangeJournal | None,
    root: Path | None,
) -> dict[str, Any] | None:
    """授权主会话的单读补充。只返回序号、闭集类别及核对过的变更号。"""
    events = log.events
    if (
        str(log.session_id) != session_id
        or log.meta.session_id != session_id
        or any(
            e.type is SessionEventType.SESSION_CREATED and e.data.get("session_id") != session_id
            for e in events
        )
    ):
        return None
    session = list(evidence_in_session(events, formal_id=task_id))
    history = [turn for turn in session if turn.task_id == task_id]
    sources = _change_sources(events, session, task_id) if history and journal and root else {}
    statuses: dict[str, str | None] = {}

    def change_for(call: SessionEvent, result: SessionEvent) -> str | None:
        key = _change_id(result)
        if not key or key not in sources or journal is None or root is None:
            return None
        origin, created = sources[key]
        # 只为显示窗口内的变更点读，每个号（包括失败）在本次详情中最多读一次。
        if key not in statuses:
            statuses[key] = _source_status(journal, root, session_id, key, origin, created)
        status = statuses[key]
        if not status:
            return None
        if origin is call or (
            created.seq < call.seq and _matches_reference(call, result, key, status, origin)
        ):
            return key
        return None

    turns = []
    truncated = len(history) > _TRACE_TURNS
    for item in history[-_TRACE_TURNS:]:
        tools = []
        pairs = list(item.calls_with_results())
        truncated |= len(pairs) > _TRACE_CALLS
        for call, result in pairs[-_TRACE_CALLS:]:
            name = call.data.get("name")
            outcome = _trace_outcome(result)
            tools.append(
                {
                    "step": call.data["step"],
                    "call_seq": call.seq,
                    "tool": name if name in _TRACE_TOOLS else "other",
                    "result_seq": result.seq if result else None,
                    "outcome": outcome,
                    "change_id": change_for(call, result)
                    if result is not None and outcome == "success"
                    else None,
                }
            )
        turns.append({"turn": item.turn, "end_reason": item.end_reason, "tools": tools})
    return {"task_id": task_id, "session_id": session_id, "truncated": truncated, "turns": turns}


def serialize_unified_task_view(
    task: UnifiedTask,
    runtime: Any,
    state: Any,
    *,
    session_ids: list[str] | None = None,
    log: Any | None = None,
) -> dict[str, Any]:
    """正式任务的一条任务中心记录：身份与四态来自 UnifiedTask，会话字段只作兼容投影。

    一个 UnifiedTask 恒定输出一条；`primary_session_id` 为空的合法任务照样展示。
    """
    # 同一会话可有多个任务，不能用会话当前 Goal 的核验、阻塞、轮次或审批填空。
    primary = task.links.primary_session_id
    linked = list(dict.fromkeys(([primary] if primary else []) + list(session_ids or [])))
    sid = primary or (linked[0] if linked else "")
    # DAG 的受阻节点不妨碍独立节点继续执行、等待审批。
    live = task.status not in TERMINAL and task.status is not UnifiedTaskStatus.PAUSED
    turns = turns_of_task(log.events, task.id, formal=True) if log is not None else []
    open_turn = open_turn_no(log.events) if log is not None and turns and live else None
    if open_turn not in turns:
        open_turn = None
    running = open_turn is not None and _running(state, sid)
    pending = 0
    if primary and live:
        now = runtime.clock.now()
        pending = sum(
            1
            for approval in state.broker.pending(primary)
            if approval.task_id == task.id
            and (approval.expires_at is None or approval.expires_at > now)
        )
    verification = task.verification
    verified = bool(
        verification and verification.verified and verification.source is not TaskActor.MODEL
    )
    vstate = None if verification is None else ("verified" if verified else "unverified")
    projection: TaskStatus | None = None
    reason = blocker = None
    if task.status is UnifiedTaskStatus.BLOCKED:
        projection = TaskStatus.BLOCKED
        failure = current_step_failure(task)
        if failure:
            step, interrupted = failure
            # 仅展示步骤标识，不透传可能包含工具参数或凭据的错误原文。
            blocker = f"步骤 {step.id}"
            if interrupted:
                projection = TaskStatus.NEEDS_REPAIR
                reason = f"{blocker} 在服务重启时中断，结果未知。请先核对执行记录，不会自动重试。"
            else:
                reason = f"{blocker} 执行失败，请核对执行记录。"
    elif task.status is UnifiedTaskStatus.COMPLETED:
        projection = TaskStatus.COMPLETE if verified else TaskStatus.UNVERIFIED
    elif task.status is UnifiedTaskStatus.PAUSED:
        projection = TaskStatus.PAUSED
        if task.round_budget.exhausted:
            reason = "任务总轮数已用完，请核对执行记录后追加。"
    elif live:
        projection = TaskStatus.ACTIVE
    record: dict[str, Any] = {
        "task_id": task.id,
        "source": "unified",
        "primary_session_id": primary,
        "session_ids": linked,
        "session_id": sid,
        "status": task.status.value,
        "verification": vstate or "unknown",
        "run_state": _state_text(task.run_state),
        "notify_state": _state_text(task.notify_state),
        "requirements_version": task.requirements_version,
        "name": task.name,
        "description": task.description,
        "objective": task.brief.objective,
        "revision": task.revision,
        "actions": unified_task_actions(task, busy=running or pending > 0),
        "title": task.name,
        "cwd": task.links.workspace or (log.meta.cwd if log is not None else None),
        "parent_session": None,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "task_status": _state_text(projection),
        "goal_id": None,
        "phase": None,
        "drivable": False,
        "reason": reason,
        "round_no": turns[-1] if turns else None,
        "max_rounds": None,
        "rounds_started": len(turns),
        "round_budget": task.round_budget.model_dump(mode="json"),
        "operation_mode": task.operation_mode.value,
        "blocker": blocker,
        "completion_verified": None if verification is None else verified,
        "verification_state": vstate,
        "verification_source": verification.source.value if verification else None,
        "verification_reason": verification.reason if verification else None,
        "pending_approvals": pending,
        "running": running,
        "driver_inflight": open_turn is not None and _driver_inflight(state, sid),
        "open_turn": open_turn,
    }
    # FIX-05：原任务书摘要，前端变更确认卡片用它与提案 patch 对照（原要求 → 新要求）。
    brief = getattr(task, "brief", None)
    if brief is not None:
        record["brief"] = {
            "objective": getattr(brief, "objective", ""),
            "requirements": list(getattr(brief, "requirements", []) or []),
            "constraints": list(getattr(brief, "constraints", []) or []),
            "deliverables": list(getattr(brief, "deliverables", []) or []),
            "acceptance": [
                {
                    "kind": c.kind.value,
                    "path": c.path,
                    "value": c.value,
                    "command": c.command,
                    "timeout_s": c.timeout_s,
                }
                for c in getattr(brief, "acceptance", []) or []
            ],
        }
    # FIX-05：把待确认的任务要求变更提案带给前端（脱敏：不含 confirm_token），
    # 用户在任务中心直接确认/拒绝，不再要求手工构造 PATCH 或复制 CONFIRM:<token>。
    # CLOSE-03：同时带出 proposal_hash（校验指纹，非机密）——前端确认/拒绝时回传，
    # 后端比对不一致即 409，保证"看到 A → 确认/拒绝 A"。
    proposal = getattr(task, "brief_change_proposal", None)
    if isinstance(proposal, dict) and proposal:
        patch = proposal.get("patch")
        record["brief_change_proposal"] = {
            "proposal_hash": proposal.get("proposal_hash", ""),
            "base_version": proposal.get("base_version"),
            "patch": patch if isinstance(patch, dict) else {},
            "reason": proposal.get("reason", ""),
            "source_event_seq": proposal.get("source_event_seq"),
            "needs_confirm": bool(proposal.get("needs_confirm")),
            "at": proposal.get("at", ""),
        }
    return record


def serialize_legacy_goal_view(runtime: Any, state: Any, log: Any) -> dict[str, Any]:
    """旧 Goal-only 会话的只读兼容投影：合成稳定 task_id，不建正式任务。"""
    record = serialize_task(runtime, state, log)
    sid = str(record["session_id"])
    record.update(
        {
            "task_id": f"goal:{sid}",
            "source": "legacy_goal",
            "primary_session_id": sid,
            "session_ids": [sid],
            "status": "unknown",
            "verification": _state_text(record.get("verification_state")),
            "run_state": "unknown",
            "notify_state": "unknown",
            "requirements_version": None,
            "name": record.get("title") or sid,
            "description": "",
            "revision": record.get("revision"),
            "actions": {
                "pause": record["actions"]["pause"],
                "resume": record["actions"]["resume"],
                "clear": record["actions"]["clear"],
                "confirm": record["actions"]["confirm"],
                "reverify": record["actions"]["reverify"],
                "cancel": False,
                "archive": False,
                "amend": False,
                "verify": False,
                "cancel_turn": False,
                "cancel_driver": False,
            },
        }
    )
    return record


def _message_text_at(
    events: Any, event_type: SessionEventType, *, reverse: bool, limit: int
) -> str:
    """按方向找首/末条非空指定类型消息：raw content 的 text block 按空格拼接后截断。

    与 `Message.text` 的差异是有意的：这里直接读未反序列化的 raw 载荷（坏载荷跳过而不抛），
    多个 text block 之间保留空格分隔（面向界面展示的摘要）。
    """
    ordered = reversed(events) if reverse else events
    for event in ordered:
        if event.type is not event_type:
            continue
        parts = event_message_text_parts(event)
        if parts is None:
            continue
        text = " ".join(part.strip() for part in parts if part.strip())
        if text:
            return clip_text(text, limit)
    return ""


def last_assistant_summary(events: Any, limit: int = _CLIP) -> str:
    return _message_text_at(events, SessionEventType.ASSISTANT_MESSAGE, reverse=True, limit=limit)


def first_user_text(events: Any, limit: int = 240) -> str:
    """会话第一条用户消息：子代理里就是委派时写的任务描述（prompt）。"""
    return _message_text_at(events, SessionEventType.USER_MESSAGE, reverse=False, limit=limit)


def count_tool_calls(events: Any) -> int:
    return sum(1 for event in events if event.type is SessionEventType.TOOL_CALL)


def _delete_approval_fields(item: Any) -> dict[str, Any]:
    """删除审批卡的可选展示字段 + shell 删除命令的守则提示。

    影响面由 `delete_path` 定义在 `ApprovalRequest.arguments['delete_impact']` 里承载
    （审批表结构不变、字段可选、旧审批请求没有这些键）；这里只做透传与脱敏。
    """
    arguments = getattr(item, "arguments", None) or {}
    out: dict[str, Any] = {}
    command = arguments.get("command") if isinstance(arguments, dict) else None
    if isinstance(command, str):
        hint = delete_command_hint(command)
        if hint is not None:
            out["delete_hint"] = hint
    if str(getattr(item, "tool", "")) != "delete_path" or not isinstance(arguments, dict):
        return out
    card = arguments.get("delete_impact")
    if not isinstance(card, dict):
        return out
    impact = card.get("impact")
    entries = card.get("entries")
    out["delete_impact"] = redact_value(impact if isinstance(impact, dict) else {})
    out["delete_entries"] = redact_value(entries if isinstance(entries, list) else [])
    out["delete_permanent"] = bool(card.get("permanent", False))
    out["delete_risky"] = bool(card.get("risky", False))
    # 卡面措辞与实际通道同源：直接透传执行层算出的 channel / wording。
    if isinstance(card.get("channel"), str):
        out["delete_channel"] = card["channel"]
    if isinstance(card.get("wording"), str):
        out["delete_wording"] = card["wording"]
    return out


def approval_payload(item: Any, meta: dict[str, Any] | None) -> dict[str, Any]:
    """审批条目的完整产品元信息；敏感参数脱敏后再给界面。

    `must_confirm` 是后端明确的强制逐次确认标记；`rememberable` 只在后端未要求强制
    确认时为真（只有后端明确允许记忆授权时才展示「本会话全部允许」）。
    """
    info = meta or {}
    must_confirm = bool(getattr(item, "must_confirm", False))
    rememberable = bool(info.get("rememberable", not must_confirm)) and not must_confirm
    payload = {
        "approval_id": item.tool_call_id,
        "session_id": item.session_id,
        "tool_call_id": item.tool_call_id,
        "tool": item.tool,
        "arguments": redact_value(item.arguments or {}),
        "danger": str(item.danger),
        "reason": item.reason,
        "must_confirm": must_confirm,
        "rememberable": rememberable,
        "rememberable_known": True,
        "requested_at": info.get("requested_at"),
        "timeout_at": info.get("timeout_at"),
    }
    # 可选字段：只在 delete_path 或命中 shell 删除命令引导时出现，其它审批形状逐字不变。
    payload.update(_delete_approval_fields(item))
    return payload


def settings_with_budget(runtime: Any) -> dict[str, Any]:
    """`GET/PATCH /settings` 的响应：原字段不变，追加 `llm_budget` 原始预算视图。"""
    view: dict[str, Any] = dict(runtime.settings_view())
    token_guard = view.get("token_guard") or {}
    settings = runtime.settings
    context_window = token_guard.get("context_window")
    if context_window is None and getattr(settings, "context_window", 0) > 0:
        context_window = settings.context_window
    view["llm_budget"] = {
        "context_window": context_window,
        "max_output_tokens": getattr(settings, "max_output_tokens", 0) or None,
        "safety_margin_tokens": getattr(settings, "safety_margin_tokens", 0) or None,
        "source": token_guard.get("source") or "unknown",
        "enabled": token_guard.get("enabled"),
        "reason": token_guard.get("reason"),
        "effective_input_budget": token_guard.get("effective_input_budget"),
        "output_reserve": token_guard.get("output_reserve"),
    }
    return view


def settings_diagnostic_view(runtime: Any) -> dict[str, Any]:
    """`GET /settings/effective`：脱敏有效配置，由 `Settings.diagnostic_view()` 提供。

    函数本身由 config.py 提供；这里只做接线，绝不回显完整路径/密钥/Cookie/原始环境变量。
    `runtime` 由 `get_runtime()` 保证非空且总带 `settings`（`Runtime.settings`）。
    """
    view = runtime.settings.diagnostic_view()
    return (
        {**view, "available": True}
        if isinstance(view, dict)
        else {
            "available": False,
            "reason": "diagnostic_view returned non-dict",
        }
    )


def serialize_memory(record: MemoryRecord, *, retired: set[str]) -> dict[str, Any]:
    data = record.model_dump(mode="json")
    data["active"] = record.id not in retired
    return data


def serialize_experience(record: MemoryRecord, *, retired: set[str]) -> dict[str, Any]:
    data = serialize_memory(record, retired=retired)
    meta = data.get("experience")
    if isinstance(meta, dict):
        meta.setdefault("type", None)
    return data


def reverify_goal(log: Any, runtime: Any, goal: Any) -> tuple[bool, str, list[str]]:
    """对已声明完成的目标重跑核验器（绕过已持久化的旧结论，直接比对实际环境）。

    返回 `(check_verified, reason, evidence)`；不修改任何状态，由调用方落盘。
    """
    workspace = session_workspace(log, runtime)
    probe = goal
    persisted = goal.verification
    if persisted is not None and str(persisted.state) == "verified":
        return True, persisted.reason, list(persisted.evidence)
    # 绕过已持久化结论：以"尚未核验"的目标快照重算（结构校验 + 权威验收条件比对）。
    probe = goal.model_copy(update={"verification": None})
    check = verify_completion(
        log.events, probe, workspace=workspace, shell_sandbox=shell_sandbox_of(runtime)
    )
    return check.verified, check.reason, list(check.evidence)


# 产品可见的会话事件白名单（回放 / SSE 补帧）。刻意排除：
# - `system/message`：系统提示词，绝不外发；
# - `session/created` / `step/end`：无界面价值；
# - 任何正文之外的内部诊断细节（见 sanitize_event_data）。
PRODUCT_EVENT_TYPES = frozenset(
    {
        "turn/start",
        "turn/end",
        "step/start",
        "user/message",
        "assistant/message",
        "tool/call",
        "tool/start",
        "tool/result",
        "llm/retry",
        "approval/asked",
        "approval/decided",
        "todo/update",
        "goal/change",
        "compaction",
        "context/trimmed",
        "developer/message",
        "task/lifecycle",
        "task/memory",
        "context/diagnostic",
    }
)


def sanitize_event_data(event_type: str, data: Any) -> dict[str, Any]:
    """把落盘事件载荷裁剪成产品可见形状（脱敏参数、去掉内部指令与摘要正文）。"""
    if not isinstance(data, dict):
        return {"value": data}
    payload: dict[str, Any] = dict(data)
    if event_type in ("approval/asked", "tool/call"):
        if "arguments" in payload:
            payload["arguments"] = redact_value(payload["arguments"])
    if event_type == "developer/message":
        payload.pop("message", None)
        payload["redacted"] = True
    if event_type in ("compaction", "context/trimmed"):
        # 摘要/裁剪消息正文不外发，只留计数与区间元数据。
        payload.pop("message", None)
        payload["redacted"] = True
    if event_type == "llm/retry":
        payload.pop("message", None)
    return payload


def product_event_view(event: Any) -> dict[str, Any] | None:
    """单条会话事件的产品视图；不在白名单内返回 None（不转发）。"""
    name = str(event.type)
    if name not in PRODUCT_EVENT_TYPES:
        return None
    ts = getattr(event, "ts", None)
    return {
        "seq": event.seq,
        "ts": iso_ts(ts),
        "type": name,
        "data": sanitize_event_data(name, event.data),
    }


def iter_product_event_views(
    events: Any, after_seq: int
) -> Iterator[tuple[Any, dict[str, Any] | None]]:
    """按事件流顺序产出 `after_seq` 之后的事件及其产品视图（白名单外为 None）。

    回放与 SSE 共用同一份「seq 游标 + 白名单」过滤判定，避免两条链路各写一遍。
    """
    for event in events:
        if event.seq <= after_seq:
            continue
        yield event, product_event_view(event)


__all__ = [
    "PRODUCT_EVENT_TYPES",
    "approval_payload",
    "count_tool_calls",
    "iter_product_event_views",
    "last_assistant_summary",
    "open_turn_no",
    "product_event_view",
    "recovery_view",
    "reverify_goal",
    "sanitize_event_data",
    "serialize_execution_trace",
    "serialize_experience",
    "serialize_legacy_goal_view",
    "serialize_memory",
    "serialize_task",
    "serialize_unified_task_view",
    "session_workspace",
    "settings_with_budget",
    "task_projection",
]
