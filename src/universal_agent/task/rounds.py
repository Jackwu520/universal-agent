"""统一任务执行轮与终态链（R1-09：由 bootstrap/persistent.py 归位 task 域）。

按任务书决议把 execute_unified_task_round / execute_driven_round、派发门
（_planless_dispatch + 主动认领证明注入参数）、就绪判定、输入水位检查与
终态链（finalize_task_terminal / _finalize_unified_verification / 后续动作）
搬入 task 域：runtime 以 duck-typing 注入，claim 门由组合根以 claim_block
参数注入（task 域不 import bootstrap/proactive，bootstrap -> task 单向前向）。
函数体逐字搬移。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from universal_agent.agent.loop import (
    Agent,
    AgentStatus,
    TurnResult,
)
from universal_agent.agent.runtime_events import (
    EVENT_AGENT_TURN_STOPPING,
    EVENT_NOTICE,
    NoticeRaised,
    TurnStopDecision,
    TurnStopGate,
)
from universal_agent.config.settings import Settings
from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.cancel import CancelCause
from universal_agent.kernel.clock import Clock
from universal_agent.kernel.goal import (
    Goal,
    GoalAction,
    GoalError,
    GoalPhase,
    GoalStaleError,
    VerificationSource,
    VerificationState,
)
from universal_agent.kernel.task import (
    PlanStepStatus,
    TaskActor,
    TaskRunState,
    TaskVerification,
    UnifiedTask,
)
from universal_agent.session.events import (
    SessionEvent,
    SessionEventType,
    TurnEndReason,
)
from universal_agent.session.goal import (
    SessionGoalService,
    fold_goal,
)
from universal_agent.session.log import SessionLog
from universal_agent.task.driver import (
    DRIVER_INBOX_SOURCE,
    CompletionCheck,
    NoReadyReason,
    RoundDisposition,
    RoundFollowUp,
    TaskStatus,
    assess_task,
    begin_round,
    build_first_execution_instruction,
    build_replan_instruction,
    build_round_instruction,
    classify_no_ready,
    decide_after_round,
    recovery_notes,
)
from universal_agent.task.service import (
    TaskManagementError,
    TaskNotifyPhase,
    UnifiedTaskService,
)
from universal_agent.task.verification import shell_sandbox_of


class RoundRuntime(Protocol):
    """执行轮对 runtime 的 duck-typing 契约（组合根结构性满足）。

    只声明执行轮真实消费的面；task 域不反向 import bootstrap，
    Runtime 结构性满足本协议即可接入（FIX-04：统一契约由组合根注入）。
    """

    unified_tasks: UnifiedTaskService
    clock: Clock
    notice_bus: TypedEventBus
    settings: Settings


_LOGGER = logging.getLogger(__name__)

# 已由结构化原因分类的运行态：没有新事件（子任务回传/审批释放）就不再空转；
# WAIT_INPUT（FIX-01）例外：有新用户输入时恢复驱动。
_WAIT_RUN_STATES = frozenset(
    {
        TaskRunState.WAIT_CHILD.value,
        TaskRunState.WAIT_APPROVAL.value,
        TaskRunState.WAIT_VERIFY.value,
        TaskRunState.WAIT_INPUT.value,
    }
)


@dataclass(frozen=True, slots=True)
class RoundReport:
    """一轮驱动的结果摘要（给测试、日志与后续接口用）。"""

    ran: bool
    disposition: RoundDisposition | None = None
    detail: str | None = None
    # 无 ready 步骤时的结构化原因；不是通过 progress 猜出来的完成结论。
    no_ready_reason: NoReadyReason | None = None
    verification: TaskVerification | None = None


RoundBody = Callable[[SessionLog, Agent, TypedEventBus], Awaitable[None]]


class TaskHost(Protocol):
    """驱动与"会话写入权"之间的契约。"""

    async def with_session(self, session_id: str, body: RoundBody) -> bool:
        """取得会话独占权（必要时修复半开日志），在锁内执行 `body`。

        会话正被其他执行者占用时返回 False（不等待、不抢写）。
        """
        ...

    def cancel_active(self, session_id: str, *, cause: CancelCause, reason: str | None) -> bool:
        """取消该会话当前正在进行的驱动轮次（停机/清理用）。"""
        ...


def _bind_goal_stop_gate(
    bus: TypedEventBus, log: SessionLog, goal_id: str, *, max_nudges: int = 1
) -> None:
    """在 `agent/turn-stopping` 插口上验证"模型说完了"：目标没标记完成就不放行。

    零监听者时这个插口不做任何事。驱动轮次挂上它之后：
    - 第一次"无工具调用 + finish=stop + 目标仍 active" → NUDGE（提醒进下一步 system）；
    - 还是这样 → STOP（本轮以 `blocked` 收尾，原因 `TURN_STOPPED`），由驱动落成
      目标阻塞原因，而不是把"模型宣称完成"当成完成。

    只读当前日志（`log.events`）：模型如果在轮内调用了 `update_goal complete`，
    收尾时看到的就是 complete，钩子原样放行。
    """

    nudges = 0

    async def handler(gate: TurnStopGate) -> TurnStopGate | None:
        nonlocal nudges
        if gate.finish != "stop" or gate.tool_calls != 0:
            return None
        goal = fold_goal(log.events)
        if goal is None or goal.id != goal_id or goal.phase is not GoalPhase.ACTIVE:
            return None
        if nudges < max_nudges:
            nudges += 1
            note = (
                '目标仍未标记完成：如果目标已经达成，请调用 update_goal(action="complete") '
                '并说明实际证据；如果受阻，请调用 update_goal(action="block", reason="…") '
                "并说清外部条件；否则继续推进未完成的部分。"
            )
            return replace(gate, decision=TurnStopDecision.NUDGE, notes=(note,))
        return replace(
            gate,
            decision=TurnStopDecision.STOP,
            reason="目标未标记完成，模型停止推进",
        )

    bus.on(EVENT_AGENT_TURN_STOPPING, handler)


def _workspace_for(log: SessionLog, runtime: RoundRuntime) -> Path | None:
    """核验权威验收条件时读取实际环境的工作区根目录（会话 cwd 优先）。"""
    cwd = log.meta.cwd
    if cwd:
        return Path(cwd)
    if getattr(log.meta, "personal", False):
        personal = getattr(runtime, "personal_workspace", None)
        return Path(personal) if personal else None
    workspace = getattr(runtime.settings, "workspace", None)
    return Path(workspace) if workspace else None


_TERMINAL_STATUSES = frozenset({"completed", "cancelled", "archived"})


def _terminal_notice_type(disposition: RoundDisposition | None) -> Any | None:
    """把终态判定映射成既有通知类型；非终态判定不发完成通知。"""
    from universal_agent.notification.contracts import NoticeType

    if disposition in (RoundDisposition.BLOCK, RoundDisposition.WAIT_BLOCKED):
        return NoticeType.TASK_BLOCKED
    if disposition is RoundDisposition.COMPLETE_UNVERIFIED:
        return NoticeType.TASK_FAILED
    if disposition is RoundDisposition.COMPLETE:
        return NoticeType.TASK_COMPLETED
    return None


def _settlement_incomplete(result: Any) -> bool:
    """结算清单是否仍有失败项（FIX-02：兼容整体 ok=True 但子代理带错误的返回）。"""
    if not isinstance(result, dict):
        return False
    if result.get("ok") is False or result.get("partial") is True:
        return True
    subagents = result.get("subagents")
    if isinstance(subagents, dict):
        if subagents.get("ok") is False or subagents.get("error"):
            return True
        for key in ("failed", "errors"):
            value = subagents.get(key)
            if isinstance(value, (list, tuple, dict, set)) and value:
                return True
    return False


async def settle_task_cancellation(
    runtime: Any,
    task_id: str,
    *,
    reason: str,
    actor: TaskActor | str = TaskActor.USER,
    raise_on_error: bool = False,
) -> dict[str, Any] | None:
    """任务取消/终态的统一异步结算：审批、授权、resume 与子代理登记（幂等）。

    所有控制入口（HTTP/心跳/模型工具/编排/终态级联）共用本实现；安全域
    `cancel_for_task` 自身幂等，重复调用不会二次撤权/重复取消。runtime 未装配
    approvals 的轻量上下文返回 None（不伪造结算结果）。

    `raise_on_error=True` 供终态结算恢复判定"是否真的成功"：默认入口保持
    "业务已落盘，失败只记日志不打断响应"；需要保留待结算标记的调用方据此区分。
    FIX-02：不仅看异常，也检查结算清单中的部分失败标记（如子代理取消失败），
    避免"审批已撤但子代理未停"被当成全部完成而清除 settlement_pending。
    """
    approvals = getattr(runtime, "approvals", None)
    if approvals is None:
        return None
    actor_value = actor.value if isinstance(actor, TaskActor) else str(actor)
    try:
        result: dict[str, Any] | None = await approvals.cancel_for_task_settlement(
            task_id,
            reason,
            actor=actor_value,
            subagent_runs=getattr(runtime, "subagent_runs", None),
        )
    except Exception:
        # 业务取消/终态已落盘：结算失败只记日志，不回滚业务状态、不打断入口响应。
        _LOGGER.warning("task cancellation settlement failed for %s", task_id, exc_info=True)
        if raise_on_error:
            raise
        return None
    if _settlement_incomplete(result):
        _LOGGER.warning("task cancellation settlement incomplete for %s", task_id)
        if raise_on_error:
            raise RuntimeError("task cancellation settlement incomplete")
    return result


async def cancel_unified_task(
    runtime: Any,
    task_id: str,
    *,
    actor: TaskActor = TaskActor.USER,
    reason: str = "",
    session_id: str | None = None,
) -> tuple[Any, dict[str, Any] | None]:
    """统一任务取消的唯一生产链：业务取消 → 异步权限/审批/子代理结算。"""
    task = runtime.unified_tasks.cancel(task_id, actor=actor, reason=reason, session_id=session_id)
    settlement = await settle_task_cancellation(
        runtime, task_id, reason=reason or "unified task cancelled", actor=actor
    )
    return task, settlement


async def control_heartbeat_unified_task(
    runtime: Any,
    heartbeat_task_id: str,
    action: str,
    *,
    reason: str = "",
) -> None:
    """心跳暂停/恢复/取消同步绑定统一任务的唯一实现。

    保持既有操作语义：pause/resume 以心跳自身状态为准（统一任务冲突忽略）；
    cancel 取消绑定任务后按统一结算链撤回权限/审批/子代理，未绑定任务时仍按
    心跳任务 id 结算。
    """
    service = runtime.unified_tasks
    find = getattr(service, "find_by_heartbeat", None)
    unified = find(heartbeat_task_id) if find is not None else None
    if action == "pause":
        if unified is None:
            return
        try:
            service.pause(unified.id, actor=TaskActor.USER, reason=reason)
        except TaskManagementError:
            pass
        return
    if action == "resume":
        if unified is None:
            return
        try:
            service.resume(unified.id, actor=TaskActor.USER)
        except TaskManagementError:
            pass
        return
    if action == "cancel":
        if unified is not None:
            await cancel_unified_task(runtime, unified.id, actor=TaskActor.USER, reason=reason)
        else:
            await settle_task_cancellation(
                runtime, heartbeat_task_id, reason=reason, actor=TaskActor.USER
            )
        return
    raise ValueError(f"unsupported heartbeat task control action {action!r}")


async def _settle_terminal_permissions(runtime: RoundRuntime, task_id: str, task: Any) -> bool:
    """结算剩余执行权限/审批/子任务；返回是否全部成功（失败只记日志，不回滚终态）。

    调用方限制：统一结算入口（内部复用 authorization.cancel_for_task，幂等）；
    `mark_task_terminal` 只接受 cancelled/archived，completed 由 complete() 内的
    A-2 terminal callback（同步版）登记，这里不重复调用，避免越界改授权服务。

    FIX-01：返回值供调用方决定是否清除 `settlement_pending` 标记；任何一步失败
    都保留标记，让下次启动补偿幂等重试，而不是把未完成的结算当成已清账。
    """
    ok = True
    try:
        await settle_task_cancellation(
            runtime,
            task_id,
            reason="unified task terminal settlement",
            actor=TaskActor.SYSTEM,
            raise_on_error=True,
        )
    except Exception:
        ok = False
        _LOGGER.warning("terminal permission settlement failed for %s", task_id, exc_info=True)
    service = runtime.unified_tasks
    for child_id in task.links.child_ids:
        child = service.get(child_id)
        if child is None or str(child.status.value) in _TERMINAL_STATUSES:
            continue
        try:
            service.cancel(child_id, actor=TaskActor.SYSTEM, reason="parent reached terminal")
        except Exception:
            ok = False
            _LOGGER.warning("terminal child settlement failed for %s", child_id, exc_info=True)
    return ok


def _clear_settlement_pending(service: Any, task_id: str, *, reason: str) -> None:
    """结算成功后清除待结算标记（旧 service 桩无此方法时安全跳过）。"""
    setter = getattr(service, "set_settlement_pending", None)
    if not callable(setter):
        return
    try:
        setter(task_id, False, reason=reason)
    except Exception:
        _LOGGER.warning("could not clear settlement marker for %s", task_id, exc_info=True)


async def reconcile_terminal_settlements(runtime: Any) -> dict[str, int]:
    """启动补偿：终态已落盘但异步结算未完成的任务只补幂等结算，不重跑业务。

    与 `recover_task_notifications` 明确分工：本函数只负责终态副作用（权限/审批/
    子代理/子任务级联），通知补发由通知恢复独立完成。FIX-01：完成（verified）时
    `complete()` 持久化 `settlement_pending=True`（与 notify_state 解耦，通知已读
    也能登记）；旧数据兼容保留 `notify_state == pending` 判据。结算全部成功才清
    标记；结算失败保留标记，下次启动重试（重复执行依赖安全域 `cancel_for_task`
    与 `service.cancel` 的幂等性，不引入额外恢复框架）。
    """
    service = getattr(runtime, "unified_tasks", None)
    stats = {"reconciled": 0, "skipped": 0}
    if service is None:
        return stats
    try:
        tasks = service.list_tasks()
    except (AttributeError, TypeError):
        return stats
    notifications = getattr(runtime, "notifications", None)
    for task in tasks:
        status = str(getattr(getattr(task, "status", None), "value", getattr(task, "status", "")))
        if status not in _TERMINAL_STATUSES:
            continue
        phase = str(getattr(task, "notify_state", "") or "").strip().lower()
        legacy_pending = phase == TaskNotifyPhase.PENDING.value
        marker = bool(getattr(task, "settlement_pending", False))
        if not marker and not legacy_pending:
            stats["skipped"] += 1
            continue
        try:
            settled = await _settle_terminal_permissions(runtime, task.id, task)
            if not settled:
                # 结算未成功：保留待结算标记（marker 或旧 pending 都不清），下次再补。
                stats["skipped"] += 1
                continue
            if marker:
                _clear_settlement_pending(service, task.id, reason="terminal settlement reconciled")
            if notifications is None and legacy_pending:
                # 无通知服务时与 finalize 一致：结算完成后清掉旧等待标记，避免每次
                # 重启重复进入补偿。
                with contextlib.suppress(TaskManagementError):
                    service.set_notify_state(
                        task.id,
                        TaskNotifyPhase.NONE.value,
                        reason="terminal settlement reconciled without notification service",
                    )
            stats["reconciled"] += 1
        except Exception:
            _LOGGER.warning(
                "terminal settlement reconciliation failed for %s", task.id, exc_info=True
            )
    return stats


async def finalize_task_terminal(
    runtime: RoundRuntime,
    task_id: str,
    verification: TaskVerification,
    followup: RoundFollowUp | None = None,
    *,
    session_id: str | None = None,
    event_seq: int | None = None,
    actor: TaskActor = TaskActor.SYSTEM,
) -> RoundReport:
    """统一终态链路（唯一入口）：业务→核验→run_state→权限结算→通知→回写→独立恢复。

    ①complete() 持久化业务状态并同时持久化核验结果（②，含同步终态授权登记）；
    ③set_run_state(DONE)；④结算剩余权限/审批/子任务；⑤⑥emit_task_notice 先持久化
    通知再投递；⑦按稳定 task_id 回写 notify_state 四态；⑧投递失败只登记 FAILED，
    由既有 NotificationService.recover()/process_retries() 独立重试，绝不重跑业务。

    幂等：终态已落盘（COMPLETED 且已存通过核验）时不再重复 complete()/终态登记，
    但权限结算（安全域幂等）与通知（稳定 task_id + 版本 + seq 去重，缺记录才补发）
    仍会补齐——覆盖"状态已落盘、结算或通知尚未执行"的中断窗口。
    未通过核验（模型声明、人工否定、系统未通过）只记录核验结论，不进入终态结算。
    """
    service = runtime.unified_tasks
    task = service.get(task_id)
    if task is None:
        return RoundReport(False, detail=f"unified task {task_id} not found")
    sid = session_id or task.links.primary_session_id
    disposition = followup.disposition if followup is not None else None
    reason = (
        (followup.reason if followup is not None else None) or verification.reason or "任务状态更新"
    )
    if not verification.verified:
        service.complete(task_id, verification, actor=actor)
        return RoundReport(True, disposition, detail=reason, verification=verification)

    status_value = str(getattr(task.status, "value", task.status))
    stored = task.verification
    already_completed = status_value == "completed" and stored is not None and stored.verified
    if not already_completed:
        # ①② 业务状态 + 核验结果（complete() 内同步终态授权登记，保留）。
        task = service.complete(task_id, verification, actor=actor)
    service.set_run_state(task_id, TaskRunState.DONE.value, reason="terminal")  # ③
    settled = await _settle_terminal_permissions(runtime, task_id, task)  # ④
    if settled:
        # FIX-01：结算成功才清除待结算标记；失败保留，由启动补偿幂等重试。
        _clear_settlement_pending(service, task_id, reason="terminal settlement completed")

    state = TaskNotifyPhase.NONE.value
    notifications = getattr(runtime, "notifications", None)
    if notifications is not None:
        from universal_agent.notification.adapters import emit_task_notice
        from universal_agent.notification.contracts import NoticeType
        from universal_agent.notification.service import (
            notify_phase_from_notification,
        )

        notice_type = NoticeType.TASK_COMPLETED
        try:
            note = await emit_task_notice(
                notifications,
                task_id=task_id,  # 只用正式任务的稳定身份，不能与会话局部的 Goal ID 混用。
                session_id=sid,
                type_=notice_type,
                title=f"任务{notice_type.value}",
                body=(followup.notice if followup is not None else None) or reason,
                requirements_version=task.requirements_version,
                # 去重键必须跨重复结算稳定：不能用会随 notify_state 等后续写入
                # 增长的 task.revision，缺省用固定终态序号 0（版本段仍区分要求修订）。
                event_seq=event_seq if event_seq is not None else 0,
            )
            if note is not None:
                state = notify_phase_from_notification(note)
            else:
                # 去重命中：按已有同类型通知回写当前四态，不能写 NONE 抹掉已投递事实。
                existing = notifications.list_for_task(task_id)
                matching = [item for item in existing if item.type is notice_type]
                chosen = matching[-1] if matching else (existing[-1] if existing else None)
                state = (
                    notify_phase_from_notification(chosen)
                    if chosen is not None
                    else TaskNotifyPhase.NONE.value
                )
        except Exception:
            state = TaskNotifyPhase.FAILED.value
            _LOGGER.warning("terminal notice failed for task %s", task_id, exc_info=True)
    _record_notify_state(runtime, task_id, state, reason=reason)  # ⑦
    # ⑧ 失败恢复由通知服务既有 recover()/process_retries() 承担；业务不重跑。
    return RoundReport(
        True,
        disposition,
        detail=reason,
        verification=verification,
    )


async def _finalize_unified_verification(
    service: Any,
    task_id: str,
    workspace: Path | None,
    *,
    runtime: RoundRuntime | None = None,
    session_id: str | None = None,
    followup: RoundFollowUp | None = None,
    event_seq: int | None = None,
    events: Sequence[SessionEvent] | None = None,
) -> RoundReport | None:
    """所有步骤结束后进入最终核验；不凭 progress=1 或模型声明判 verified。

    FIX-01：没有正式步骤的 DIRECT 任务也走同一条核验链——只要它带着
    "已声明完成"（模型声明 verified=False）且业务仍活动，就用权威条件重新裁决；
    没有声明就返回 None，交给首次执行/常规驱动分支。
    """
    task = service.get(task_id)
    if task is None:
        return None
    status_value = str(getattr(task.status, "value", task.status))
    if status_value not in ("active", "blocked"):
        # 正式任务已暂停/取消/归档/完成：不进入核验与终态结算（不退回 Goal 路径）。
        return None
    if task.plan.steps:
        if any(
            step.status not in (PlanStepStatus.DONE, PlanStepStatus.SKIPPED)
            for step in task.plan.steps
        ):
            return None
    else:
        declared = task.verification
        if (
            declared is None
            or declared.verified
            or str(getattr(task.status, "value", task.status)) not in ("active", "blocked")
        ):
            return None
    # 本轮执行证据来自会话工具事件，不是模型自报；基线从任务对象读回（不重新采集）。
    if events is not None:
        try:
            service.record_session_events(task_id, events)
        except (AttributeError, TypeError):  # 兼容旧 service 桩
            pass
    baseline_snapshot = None
    try:
        baseline_snapshot = service.baseline_snapshot_for(task_id)
    except (AttributeError, TypeError):  # 兼容旧 service 桩
        pass
    verification = service.evaluate_task_verification(
        task_id, workspace=workspace, baseline_snapshot=baseline_snapshot
    )
    reason = NoReadyReason.ALL_DONE_PENDING_VERIFY
    if verification.verified:
        if runtime is None:
            # 兼容旧调用：没有 runtime 时只落业务状态，不走通知链。
            service.complete(task_id, verification)
        else:
            await finalize_task_terminal(
                runtime,
                task_id,
                verification,
                followup,
                session_id=session_id,
                event_seq=event_seq,
            )
        return RoundReport(
            True,
            detail=verification.reason,
            no_ready_reason=reason,
            verification=verification,
        )
    service.set_run_state(task_id, TaskRunState.WAIT_VERIFY.value, reason=verification.reason)
    return RoundReport(
        True,
        detail=verification.reason,
        no_ready_reason=reason,
        verification=verification,
    )


def _has_user_input_since(log: SessionLog, watermark: int) -> bool:
    """水位之后是否出现过真实用户消息（USER_MESSAGE）。

    驱动指令是 developer 消息（source=driver），不算用户输入；模型子代理回传、
    工具事件也不算。只有用户新发言才能再次唤醒无计划任务的派发。
    """
    return any(
        event.type is SessionEventType.USER_MESSAGE and event.seq > watermark
        for event in log.events
    )


def _planless_dispatch(
    service: Any,
    task_id: str,
    task: Any,
    log: SessionLog,
    reason: NoReadyReason,
    claim_block: Callable[[Any, str], str | None] | None = None,
) -> tuple[str, str] | None:
    """FIX-01：无 ready 步骤时，判定是否把任务交给既有 Agent Loop。

    - 新任务有明确目标、授权有效、尚未执行过 → 首次执行（模型自主选路径）；
    - 计划失效但目标仍清晰 → 按要求版本受控重规划（每版本一次）；
    - 已派发过且没有新用户输入 → None（进入结构化等待，不空转）；
    - 门禁不过（未激活/无目标/撤权/认领未绑定）→ None（绝不绕过权限）。
    """
    if reason is NoReadyReason.MISSING_INPUT:
        prefix = "dispatch_first_execution"
        build = build_first_execution_instruction
    elif reason is NoReadyReason.PLAN_INVALID:
        version = task.requirements_version or 1
        prefix = f"dispatch_replan_v{int(version)}"
        build = build_replan_instruction
    else:
        return None
    block = None
    try:
        block = service.first_execution_block_reason(task_id)
    except (AttributeError, TypeError):  # 兼容旧 service 桩
        block = None if task.brief.objective.strip() else "task has no objective"
    if block is None and claim_block is not None:
        # CLOSE-02 强化：最终执行入口与认领路径同规则——认领未证明有效
        # （未 BOUND）的主动任务在这里被拒绝派发，不依赖事后 pause()。
        block = claim_block(task, str(log.session_id))
    if block is not None:
        return None
    watermark = None
    try:
        watermark = service.dispatch_watermark(task_id, prefix)
    except (AttributeError, TypeError):
        watermark = None
    if watermark is not None and not _has_user_input_since(log, watermark):
        return None
    # 这里只选指令。与 DAG、审批续跑在同一处原子记录派发水位和总轮数。
    return prefix, build(task)


def task_workspace_matches(runtime: RoundRuntime, log: SessionLog, bound: str) -> bool:
    """原目录若被替换为指向另一项目的链接也必须停下，不比较两个 resolve 的结果。"""
    workspace = _workspace_for(log, runtime)
    if not workspace or not (log.meta.cwd or getattr(log.meta, "personal", False)):
        return False
    expected = Path(bound) if bound else workspace
    execution = getattr(runtime, "execution", None)
    actual = getattr(getattr(execution, "workspace", None), "root", None)
    try:
        return (
            expected == workspace
            and expected.is_absolute()
            and expected.resolve(strict=True) == expected
            and expected.is_dir()
            and (execution is None or expected == actual)
        )
    except (OSError, ValueError, RuntimeError):
        return False


def _unified_run_state_ready(service: Any, unified: Any, log: SessionLog) -> bool:
    """sweep 门：WAIT_INPUT 的任务在有新用户输入后恢复驱动，其余等待态不空转。"""
    state = str(getattr(unified, "run_state", "") or "")
    if not state or state not in _WAIT_RUN_STATES:
        return True
    if state != TaskRunState.WAIT_INPUT.value:
        return False
    watermark = None
    try:
        watermark = service.dispatch_watermark(unified.id, "dispatch_")
    except (AttributeError, TypeError):
        watermark = None
    if watermark is None:
        return True
    return _has_user_input_since(log, watermark)


def _ready_dispatch_message(task: Any, ready: Sequence[Any]) -> str:
    """R04：后台派发只说明本次唤醒原因与执行对象。

    目标、步骤详情、并行批次与近期结果已由系统任务状态块（UnifiedTask 权威投影）
    给出，不在派发消息里重复；阻塞原因只在仍有可执行步骤时由本消息保留（任务状态块
    的阻塞原因只在无就绪步骤时展示）。
    """
    reasons = ["可执行步骤已就绪"]
    failures = tuple(getattr(task, "failures", ()) or ())
    if failures:
        last = " ".join(str(failures[-1]).split())
        if len(last) > 120:
            last = last[:119] + "…"
        reasons.append(f"上一轮阻塞：{last}")
    target = "、".join(str(getattr(step, "id", "")) for step in ready)
    return (
        f"统一任务 {getattr(task, 'id', '')} 本轮唤醒：{'；'.join(reasons)}。"
        f"执行对象：{target}。目标与步骤详情见系统任务状态块（权威来源）。"
    )


def _unified_claim_block(
    service: UnifiedTaskService,
    task: Any,
    session_id: str,
    claim_block: Callable[[Any, str], str | None] | None,
) -> str | None:
    """普通、审批与会话投递共用认领规则；没有验证器不降级主动任务。"""
    if claim_block is None:
        links = getattr(task, "links", None)
        source = getattr(task, "source", None)
        block = (
            "proactive claim verifier unavailable; dispatch denied"
            if getattr(links, "proactive_claim_id", None)
            or getattr(source, "value", source) == "proactive"
            else None
        )
    else:
        block = claim_block(task, session_id)
    if block is None:
        return None
    task_id = str(task.id)
    if str(getattr(task.status, "value", task.status)) in ("active", "blocked"):
        try:
            service.pause(task_id, actor=TaskActor.SYSTEM, reason=f"proactive claim gate: {block}")
        except Exception:
            _LOGGER.warning("claim gate: pause failed for %s (block=%s)", task_id, block)
    service.set_run_state(
        task_id, TaskRunState.BLOCKED.value, reason=f"proactive claim gate: {block}"
    )
    return block


async def execute_unified_task_round(
    *,
    runtime: RoundRuntime,
    log: SessionLog,
    agent: Agent,
    task: object,
    session_id: str,
    claim_block: Callable[[Any, str], str | None] | None = None,
) -> RoundReport:
    """统一任务的一轮续跑：沿用同一个 Agent Loop，不新建规划器或执行器。

    程序只做三件事：算可执行步骤、注入必要状态、用实际证据推进步骤；
    理解、决策和工具调用仍由模型在既有 Loop 内完成。
    """
    service = runtime.unified_tasks
    task_id = str(getattr(task, "id", ""))
    try:
        fresh = service.get(task_id) if task_id else None
    except (AttributeError, TypeError):  # 兼容旧 service 桩
        fresh = None
    subject = fresh if fresh is not None else task
    status_value = str(
        getattr(getattr(subject, "status", None), "value", getattr(subject, "status", ""))
    )
    if status_value in ("paused", "cancelled", "completed", "archived"):
        # 正式任务处于不可执行/终态：保持原状，不派发、不推进，也不退回 Goal 路径。
        return RoundReport(False, detail=f"unified task is {status_value}")
    # 早期裁决先于 activate/证据推进；真正派发前再次复用同一门，覆盖 detached 续跑。
    block = _unified_claim_block(service, subject, session_id, claim_block)
    if block is not None:
        return RoundReport(False, detail=block)
    workspace = _workspace_for(log, runtime)
    bound = getattr(getattr(subject, "links", None), "workspace", "")
    if not task_workspace_matches(runtime, log, bound):
        reason = "任务项目与会话执行根不一致，请核对原目录后再恢复。"
        if status_value in ("active", "blocked"):
            service.pause(task_id, actor=TaskActor.SYSTEM, reason=reason)
        return RoundReport(False, detail=reason)
    # 创建入口未带 workspace 时，用会话实际工作区补齐绑定并在执行前采基线（幂等）。
    try:
        service.bind_task_workspace(task_id, workspace)
    except (AttributeError, TypeError):  # 兼容旧 service 桩
        pass
    # 程序完成绑定，不让模型为了"能开始干活"先调 bind_session/resume。
    service.activate_for_session(task_id, session_id)
    current, advanced = service.advance_from_evidence(task_id, workspace=workspace)
    if current.status.value in ("completed", "cancelled", "archived"):
        return RoundReport(False, detail=f"unified task is {current.status.value}")
    # 全部步骤已结束：先走最终核验，不再直接 return，也不凭 progress 判完成。
    # R04：该提前返回路径必须走完整终态链路（含用户通知），不能跳过。
    final_report = await _finalize_unified_verification(
        service,
        task_id,
        workspace,
        runtime=runtime,
        session_id=session_id,
        events=log.events,
    )
    if final_report is not None:
        return final_report
    if agent.status is not AgentStatus.IDLE or agent.inbox.pending() > 0:
        return RoundReport(False, detail="agent busy")
    ready = service.ready_steps(task_id)
    if not ready:
        reason = classify_no_ready(current)
        dispatched_before = True
        try:
            dispatched_before = service.has_any_dispatch(task_id)
        except (AttributeError, TypeError):
            dispatched_before = False
        dispatch = _planless_dispatch(
            service, task_id, current, log, reason, claim_block=claim_block
        )
        if dispatch is None:
            detail = f"no ready step ({reason.value}; advanced={','.join(advanced)})"
            # FIX-01：无计划且已派发过（或门禁不放行）时进入结构化等待，
            # 不再每秒重复唤醒空转；新用户输入会让 sweep 恢复驱动。
            # A no-ready reason is diagnostic, not a runtime phase. Keep the
            # persisted phase inside TaskRunState; detail/report retain the reason.
            state = {
                NoReadyReason.WAIT_CHILD: TaskRunState.WAIT_CHILD.value,
                NoReadyReason.WAIT_APPROVAL: TaskRunState.WAIT_APPROVAL.value,
                NoReadyReason.ALL_DONE_PENDING_VERIFY: TaskRunState.WAIT_VERIFY.value,
            }.get(reason, TaskRunState.BLOCKED.value)
            if (
                reason in (NoReadyReason.MISSING_INPUT, NoReadyReason.PLAN_INVALID)
                and dispatched_before
            ):
                state = TaskRunState.WAIT_INPUT.value
            service.set_run_state(task_id, state, reason=detail)
            return RoundReport(False, detail=detail, no_ready_reason=reason)
        action, message = dispatch
    else:
        action, message = "dispatch_steps", _ready_dispatch_message(current, ready)
    return await dispatch_unified_turn(
        runtime=runtime,
        log=log,
        agent=agent,
        task=current,
        action=action,
        message=message,
        claim_block=claim_block,
    )


async def dispatch_unified_turn(
    *,
    runtime: RoundRuntime,
    log: SessionLog,
    agent: Agent,
    task: UnifiedTask,
    action: str,
    message: str,
    after_turn: Callable[[TurnResult | None], Awaitable[None]] | None = None,
    claim_block: Callable[[Any, str], str | None] | None = None,
) -> RoundReport:
    """已持有主会话锁的正式派发（含审批后另起新轮），不是旧 Goal 或普通聊天。"""
    service = runtime.unified_tasks
    session_id = str(log.session_id)
    task_id = task.id
    block = _unified_claim_block(service, task, session_id, claim_block)
    if block is not None:
        return RoundReport(False, detail=block)
    revision = task.revision
    workspace = _workspace_for(log, runtime)
    if (
        agent.status is not AgentStatus.IDLE
        or agent.inbox.pending() > 0
        or log.meta.session_id != session_id
        or not task_workspace_matches(runtime, log, task.links.workspace)
        or not service.record_dispatch(
            task_id,
            action,
            session_id=session_id,
            expected_revision=revision,
            event_seq=log.events[-1].seq if log.events else 0,
        )
    ):
        return RoundReport(False, detail="task dispatch refused or round budget exhausted")
    uncertain = True
    try:
        if (
            task.revision != revision + 1
            or not task.dispatch_pending
            or service.dispatch_for_session(session_id) is not task
            or service.tool_execution_block_reason(session_id) is not None
            or not task_workspace_matches(runtime, log, task.links.workspace)
        ):
            return RoundReport(False, detail="task binding changed after budget checkpoint")
        agent.send(message, source=DRIVER_INBOX_SOURCE, task_id=task_id)
        result = await _run_reserved_turn(
            runtime=runtime,
            log=log,
            agent=agent,
            task_id=task_id,
            session_id=session_id,
            workspace=workspace,
            after_turn=after_turn,
        )
        uncertain = False
        return result
    finally:
        service.finish_dispatch(task, uncertain=uncertain)


async def _run_reserved_turn(
    *,
    runtime: RoundRuntime,
    log: SessionLog,
    agent: Agent,
    task_id: str,
    session_id: str,
    workspace: Path | None,
    after_turn: Callable[[TurnResult | None], Awaitable[None]] | None,
) -> RoundReport:
    service = runtime.unified_tasks
    turn_result = await agent.run_turn()
    if after_turn is not None:
        await after_turn(turn_result)
    current = service.get(task_id)
    if current is None or current.status.value not in ("active", "blocked"):
        return RoundReport(True, detail="task stopped during dispatch")
    # R03/FIX-02：用户取消当前轮次只停止本轮，不在此改写正式任务业务状态。
    # 是否把正式任务落为可恢复的 paused 由 /sessions/{id}/cancel 按显式 scope
    # （driver/all）决定，不能仅凭 cancel_cause=user 就暂停整个任务（scope=turn
    # 只停当前轮次）。轮次结束把运行态归 IDLE，任务保持原业务状态等待下一次驱动。
    if (
        turn_result is not None
        and str(getattr(turn_result, "reason", "")) == TurnEndReason.ABORTED.value
        and str(getattr(turn_result, "cancel_cause", "") or "") == "user"
    ):
        try:
            service.set_run_state(task_id, TaskRunState.IDLE.value, reason="user cancelled round")
        except TaskManagementError:
            pass
        return RoundReport(True, RoundDisposition.PAUSE, detail="用户取消")
    finished, advanced = service.advance_from_evidence(task_id, workspace=workspace)
    final_report = await _finalize_unified_verification(
        service,
        task_id,
        workspace,
        runtime=runtime,
        session_id=session_id,
        events=log.events,
    )
    if final_report is not None:
        return final_report
    service.set_run_state(task_id, TaskRunState.IDLE.value, reason="round finished")
    return RoundReport(
        True,
        detail=f"unified task {task_id}; advanced={','.join(advanced)}; progress={finished.progress}",
    )


class _RoundGoalService(SessionGoalService):
    """驱动轮的 Goal 写入入口（G-01 / F-03）：round_start 检查点也由服务落盘。

    `round_start` 不是 `GoalAction`（`kernel/goal.py::transition` 的动作表里没有它，
    也不该有：它只是"这一轮已计数"的检查点），因此不能调用 `apply`；但写入必须留在
    `SessionGoalService` 这一族入口里，不能由调用方直接 `log.goal_change` 绕过：

    - 校验与 `apply` 同口径：目标存在、ID 一致、修订号 CAS（过期报 `GoalStaleError`），
      任何校验失败都不写日志；
    - 轮次推进复用 `begin_round`（只许 active、不得超 max_rounds），不放松状态机；
    - 事件形状与既有断言一致：`operation="round_start"`、`rounds_started+1`、
      `revision+1`、`updated_at`/`turn`/`step` 取自服务时钟与调用方。
    """

    def record_round_start(
        self,
        *,
        goal_id: str,
        revision: int,
        turn: int,
        step: int = 0,
    ) -> tuple[Goal, SessionEvent]:
        current = self.get()
        if current is None:
            raise GoalError("当前没有目标，无法开始新一轮。")
        if current.id != goal_id:
            raise GoalError(
                f"目标 ID 不匹配（请求的是 {goal_id}，当前是 {current.id}）。",
                details={"goal_id": current.id, "revision": current.revision},
            )
        if revision != current.revision:
            raise GoalStaleError(
                f"修订号过期（你带的是 {revision}，当前是 {current.revision}）。"
                "重新读取当前目标后再开始新一轮，别拿旧视图覆盖。",
                details={"goal_id": current.id, "revision": current.revision},
            )
        next_goal = begin_round(current, now=self._now())
        event = self._log.goal_change(next_goal, operation="round_start", turn=turn, step=step)
        return next_goal, event


def bound_task_for_session(service: Any, session_id: str) -> Any | None:
    """会话绑定的正式任务（任意业务状态）；仅无绑定任务才是 Goal-only 会话。"""
    if isinstance(service, UnifiedTaskService):
        return service.dispatch_for_session(session_id)
    find = getattr(service, "find_for_session", None)
    if find is not None:
        try:
            bound = find(session_id)
        except (AttributeError, TypeError):
            bound = None
        if bound is not None:
            return bound
    current = getattr(service, "current_for_session", None)
    return current(session_id) if current is not None else None


@dataclass(frozen=True, slots=True)
class _RoundTarget:
    """仅用于一次扫描。必须复制值：暂停再恢复可以在同一个任务对象上完成。"""

    session_id: str
    workspace: Path | None
    source: str
    identifier: str
    revision: int
    task_workspace: str = ""
    status: str = ""
    run_state: str | None = None
    goal_seq: int | None = None

    def matches_pending_pause(self, runtime: RoundRuntime, log: SessionLog) -> bool:
        """重扫可能读到旧的 active。只补刷从该快照连续写入的检查点/暂停。"""
        if (
            self.source != "goal"
            or self.session_id != str(log.session_id)
            or self.session_id != log.meta.session_id
            or self.workspace != _workspace_for(log, runtime)
            or self.goal_seq is None
            or not 0 <= self.goal_seq < log.next_seq
        ):
            return False
        changes = [e for e in log.events[self.goal_seq :] if e.type is SessionEventType.GOAL_CHANGE]
        if not changes or changes[0].seq != self.goal_seq or changes[-1].seq < log.flushed_count:
            return False
        if [e.data.get("operation") for e in changes[1:]] not in (
            ["pause"],
            ["round_start", "pause"],
        ):
            return False
        for index, change in enumerate(changes):
            goal = fold_goal((change,))
            phase = GoalPhase.PAUSED if change is changes[-1] else GoalPhase.ACTIVE
            if (
                goal is None
                or goal.id != self.identifier
                or goal.revision != self.revision + index
                or goal.phase is not phase
            ):
                return False
        return True

    def matches_task(self, task: UnifiedTask, *, running: bool) -> bool:
        """停止排队项需匹配原快照；开轮后允许本轮正常绑定根和推进修订。"""
        if (
            self.source != "unified"
            or self.session_id != task.links.primary_session_id
            or self.identifier != task.id
        ):
            return False
        if running:
            return task.links.workspace == self.task_workspace or (
                not self.task_workspace and task.links.workspace == str(self.workspace)
            )
        return (
            self.task_workspace == task.links.workspace
            and self.revision == task.revision
            and self.status == task.status.value
            and self.run_state == task.run_state
        )


def _resolve_round(
    runtime: RoundRuntime, log: SessionLog, session_id: str
) -> tuple[_RoundTarget, UnifiedTask | None] | None:
    """同一次查询返回身份和值对应的正式任务。跨 await 只保留身份，不重选代跑。"""
    service = runtime.unified_tasks
    if (
        str(log.session_id) != session_id
        or log.meta.session_id != session_id
        or (isinstance(service, UnifiedTaskService) and service.archive_blocks_dispatch(session_id))
    ):
        return None
    workspace = _workspace_for(log, runtime)
    unified = bound_task_for_session(service, session_id)
    if unified is not None:
        if (
            unified.links.primary_session_id != session_id
            or unified.status.value not in ("active", "blocked")
            or not _unified_run_state_ready(service, unified, log)
        ):
            return None
        target = _RoundTarget(
            session_id,
            workspace,
            "unified",
            unified.id,
            unified.revision,
            unified.links.workspace,
            unified.status.value,
            unified.run_state,
        )
        return target, unified
    # 展示回放能跳过坏快照；驱动只认最后一次变更，不能穿过残缺身份复活旧目标。
    # 先排除已结束的 Goal，避免 assess_task 在扫描时触发完成核验。
    for change in reversed(log.events):
        if change.type is SessionEventType.GOAL_CHANGE:
            # 读取模型给旧记录填充默认值；缺身份、相位或计数时不能据此开新轮。
            raw = change.data.get("goal")
            if (
                not isinstance(raw, dict)
                or raw.get("phase") != GoalPhase.ACTIVE.value
                or any(
                    type(raw.get(key)) is not int
                    for key in ("revision", "rounds_started", "max_rounds")
                )
            ):
                return None
            goal = fold_goal((change,))
            if goal is not None and goal.id.strip():
                return _RoundTarget(
                    session_id, workspace, "goal", goal.id, goal.revision, goal_seq=change.seq
                ), None
            break
    return None


def _round_target(runtime: RoundRuntime, log: SessionLog, session_id: str) -> _RoundTarget | None:
    candidate = _resolve_round(runtime, log, session_id)
    if candidate is None:
        return None
    target, unified = candidate
    # 半开轮允许入队，宿主修复后在锁内重判；不拿全日志序号做身份。
    if (
        unified is None
        and not assess_task(
            log.events, workspace=target.workspace, shell_sandbox=shell_sandbox_of(runtime)
        ).drivable
    ):
        return None
    return target


async def execute_driven_round(
    *,
    runtime: RoundRuntime,
    log: SessionLog,
    agent: Agent,
    bus: TypedEventBus,
    session_id: str,
    claim_block: Callable[[Any, str], str | None] | None = None,
) -> RoundReport:
    """在**已持有的会话独占权**内执行一轮后台续跑。

    正式任务（UnifiedTask）是唯一权威：会话绑定了正式任务时，无论其当前状态
    （ACTIVE / PAUSED / BLOCKED / PENDING / 终态）都只走统一任务链，不因它不满足
    执行条件就退回旧 Goal 路径继续执行；只有真正未绑定正式任务的 Goal-only 会话
    才保持既有 Goal 驱动行为。准入失配不写检查点；落盘后拒发同样返回 `ran=False`，
    但仍保留真实轮次计数及用户要求的暂停。
    """
    return await _drive_round(
        runtime=runtime,
        log=log,
        agent=agent,
        bus=bus,
        session_id=session_id,
        claim_block=claim_block,
        expected=None,
        stopping=None,
    )


async def _drive_round(
    *,
    runtime: RoundRuntime,
    log: SessionLog,
    agent: Agent,
    bus: TypedEventBus,
    session_id: str,
    claim_block: Callable[[Any, str], str | None] | None,
    expected: _RoundTarget | None,
    stopping: Callable[[], bool] | None,
) -> RoundReport:
    """持锁直调与排队共用入口；排队必须比较扫描身份，失配留待下次扫描。"""
    if stopping is not None and stopping():
        return RoundReport(False, detail="driver stopping")
    candidate = _resolve_round(runtime, log, session_id)
    if candidate is None or (expected is not None and candidate[0] != expected):
        detail = "driver target changed before dispatch" if expected else "no drivable target"
        return RoundReport(False, detail=detail)
    target, unified = candidate
    if unified is not None:
        return await execute_unified_task_round(
            runtime=runtime,
            log=log,
            agent=agent,
            task=unified,
            session_id=session_id,
            claim_block=claim_block,
        )
    workspace = target.workspace
    if not task_workspace_matches(runtime, log, ""):
        return RoundReport(False, detail="goal workspace mismatch")
    assessment = assess_task(
        log.events, workspace=workspace, shell_sandbox=shell_sandbox_of(runtime)
    )
    if assessment.status is not TaskStatus.ACTIVE:
        detail = f"not drivable: {assessment.status}"
        return RoundReport(False, detail=detail)
    goal = assessment.goal
    if goal is None:
        return RoundReport(False, detail="no goal")
    if agent.status is not AgentStatus.IDLE:
        return RoundReport(False, detail="agent busy")
    if agent.inbox.pending() > 0:
        return RoundReport(False, detail="inbox has pending items")

    recovery = recovery_notes(log.events)
    goal_service = _RoundGoalService(log, clock=runtime.clock)
    try:
        next_goal, round_event = goal_service.record_round_start(
            goal_id=goal.id, revision=goal.revision, turn=log.last_turn(), step=0
        )
    except GoalError as exc:
        return RoundReport(False, detail=exc.message)

    round_start_seq = round_event.seq
    checkpoint = replace(target, revision=next_goal.revision, goal_seq=round_start_seq)

    async def user_stopped(*, ran: bool) -> RoundReport:
        # 用户打断前可正常编辑同一目标的预算。打断后的任何改版以及清除、
        # 暂停再恢复、换绑、同号重建均不属于这次停止。
        expected_goal = checkpoint
        cutoff = agent.cancel_cutoff
        if cutoff is not None:
            for change in log.events[round_start_seq + 1 : cutoff]:
                if change.type is not SessionEventType.GOAL_CHANGE:
                    continue
                edited = fold_goal((change,))
                if (
                    change.data.get("operation") not in ("edit", "amend")
                    or edited is None
                    or edited.phase is not GoalPhase.ACTIVE
                    or edited.id != next_goal.id
                    or edited.rounds_started != next_goal.rounds_started
                    or edited.revision != expected_goal.revision + 1
                ):
                    return RoundReport(ran, detail="driver target changed during stop")
                expected_goal = replace(
                    expected_goal, revision=edited.revision, goal_seq=change.seq
                )
        if _resolve_round(runtime, log, session_id) != (expected_goal, None):
            return RoundReport(ran, detail="driver target changed during stop")
        pause = RoundFollowUp(
            RoundDisposition.PAUSE, reason="用户取消", notice="后台任务已暂停（用户取消）"
        )
        await _apply_followup(
            runtime,
            log,
            pause,
            goal_id=next_goal.id,
            session_id=session_id,
            event_seq=round_start_seq,
        )
        return RoundReport(ran, pause.disposition, pause.reason)

    # 1. 先写检查点，失败也不退还计数。停止已到达时把暂停接在原缓冲后，
    # 用同一写者补刷；仍失败就保留待确认前缀，不能派发或改用第二份日志。
    with agent.turn_checkpoint() as token:
        cancelled_before = token.cancelled
        try:
            await log.flush(durable=True)
        except Exception:
            if not cancelled_before and token.cause is CancelCause.USER:
                return await user_stopped(ran=False)
            raise

    # 先收到用户停止，再收到关停，仍按首因暂停；仅关停不能代用户写暂停。
    if not cancelled_before and token.cancelled:
        if token.cause is CancelCause.USER:
            return await user_stopped(ran=False)
        return RoundReport(False, detail="driver cancelled after checkpoint")
    if stopping is not None and stopping():
        return RoundReport(False, detail="driver stopping after checkpoint")
    if (
        _resolve_round(runtime, log, session_id) != (checkpoint, None)
        or not task_workspace_matches(runtime, log, "")
        or agent.status is not AgentStatus.IDLE
        or agent.inbox.pending() > 0
    ):
        return RoundReport(False, detail="driver target changed after checkpoint")

    # 2. 指令 + 收尾验证钩子，然后跑这一轮。
    prompt = build_round_instruction(
        next_goal,
        round_no=next_goal.rounds_started,
        max_rounds=next_goal.max_rounds,
        recovery=recovery,
    )
    _bind_goal_stop_gate(bus, log, next_goal.id)
    agent.send(prompt, source=DRIVER_INBOX_SOURCE, task_id=next_goal.id)
    try:
        await agent.run_turn()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # run_turn 自身约定不抛；兜底避免驱动循环空转
        _LOGGER.exception("driven round crashed (session=%s)", session_id)
        if not cancelled_before and token.cause is CancelCause.USER:
            return await user_stopped(ran=True)
        if _resolve_round(runtime, log, session_id) != (checkpoint, None):
            return RoundReport(True, detail="driver target changed during failure")
        followup = RoundFollowUp(
            RoundDisposition.BLOCK,
            reason=f"驱动执行异常：{type(exc).__name__}: {exc}"[:400],
            notice=f"后台任务已阻塞：驱动执行异常（{type(exc).__name__}）",
        )
        await _apply_followup(
            runtime,
            log,
            followup,
            goal_id=next_goal.id,
            session_id=session_id,
            event_seq=round_start_seq,
        )
        return RoundReport(True, followup.disposition, followup.reason)

    # 3. 收尾判定并落状态（按权威验收条件核验实际环境）。
    # turn/end 已写后，flush / 广播仍可收到停止。不能伪改执行事实，也不能
    # 让原本判为 CONTINUE 的目标自动再跑；更不能暂停中途替换的同号 Goal。
    if token.cause is CancelCause.USER and not cancelled_before:
        latest = fold_goal(log.events)
        if latest is None or latest.phase is GoalPhase.ACTIVE:
            return await user_stopped(ran=True)
    followup = decide_after_round(
        log.events,
        round_start_seq=round_start_seq,
        goal_id=next_goal.id,
        workspace=workspace,
        shell_sandbox=shell_sandbox_of(runtime),
    )
    await _apply_followup(
        runtime,
        log,
        followup,
        goal_id=next_goal.id,
        session_id=session_id,
        event_seq=round_start_seq,
    )
    return RoundReport(True, followup.disposition, followup.reason)


def _record_notify_state(
    runtime: RoundRuntime, task_id: str, state: str, *, reason: str = ""
) -> None:
    """通知投递结果只写通知态；按显式 task_id（含已完成/终态任务）回写。

    旧调用把 session_id 放在第二位：task_id 查不到时回退到会话解析，保持兼容；
    但不再依赖 current_for_session 的活动任务过滤——那正是完成后写不进的根因。
    """
    try:
        service = runtime.unified_tasks
        task = service.get(task_id)
        if task is None:
            find = getattr(service, "find_for_session", None)
            if find is not None:
                task = find(task_id)
        if task is not None:
            # 用户已读优先：后续投递确认/重复终态事件不得把 read 降级。
            if str(task.notify_state or "").lower() == "read" and state in (
                "submitted",
                "delivered",
                "none",
            ):
                return
            service.set_notify_state(task.id, state, reason=reason)
    except Exception:  # pragma: no cover - 通知审计旁路
        _LOGGER.warning("could not record notify state for %s", task_id, exc_info=True)


async def _apply_followup(
    runtime: RoundRuntime,
    log: SessionLog,
    followup: RoundFollowUp,
    *,
    goal_id: str,
    session_id: str,
    event_seq: int | None = None,
) -> None:
    """Goal-only 会话的轮次收尾：Goal 状态迁移与既有通知（绑定正式任务的会话
    在本函数之前已由统一任务链收敛，不再经过这里）。"""
    if followup.disposition is RoundDisposition.BLOCK:
        await _transition_goal(
            runtime,
            log,
            GoalAction.BLOCK,
            goal_id=goal_id,
            blocker=followup.reason or "未说明原因",
        )
    elif followup.disposition is RoundDisposition.PAUSE:
        await _transition_goal(runtime, log, GoalAction.PAUSE, goal_id=goal_id)
    elif followup.disposition is RoundDisposition.COMPLETE_UNVERIFIED:
        _LOGGER.warning(
            "goal %s declared complete but failed verification (session=%s): %s",
            goal_id,
            session_id,
            followup.reason,
        )
    if followup.disposition in (RoundDisposition.COMPLETE, RoundDisposition.COMPLETE_UNVERIFIED):
        check = followup.verification
        if check is not None:
            await _record_verification(
                runtime, log, goal_id=goal_id, check=check, session_id=session_id
            )
    if followup.notice:
        bus = runtime.notice_bus
        if bus is not None:
            try:
                # 只喂既有 /notices SSE；bridge 已跳过 source="task"，不会再建统一通知。
                await bus.emit(EVENT_NOTICE, NoticeRaised(text=followup.notice, source="task"))
            except Exception:
                _LOGGER.warning("notice bus emit failed for session %s", session_id, exc_info=True)

    # g1 等编号只在会话中唯一。通知只挂会话；不把它写成正式任务引用，
    # 否则投递、重试和已读回调都可能更新另一会话中恰好同号的 UnifiedTask。
    notifications = getattr(runtime, "notifications", None)
    if notifications is not None:
        from universal_agent.notification.contracts import NoticeSource
        from universal_agent.notification.service import NoticeRequest

        task_notice_type = _terminal_notice_type(followup.disposition)
        if task_notice_type is not None:
            try:
                await notifications.raise_notice(
                    NoticeRequest(
                        source=NoticeSource.TASK,
                        type=task_notice_type,
                        title="会话目标更新",
                        body=followup.notice or followup.reason or "任务状态更新",
                        session_id=session_id,
                        discriminator=f"goal:{goal_id}",
                        event_seq=event_seq,
                        channels=["inapp"],
                    )
                )
            except Exception:
                _LOGGER.warning("task notice failed for session %s", session_id, exc_info=True)


async def _record_verification(
    runtime: RoundRuntime,
    log: SessionLog,
    *,
    goal_id: str,
    check: CompletionCheck,
    session_id: str,
) -> None:
    """把核验结论写进目标快照（goal/change, operation=verify）并落盘。

    这一步是"验证结果必须可靠持久化"的落点：重启后 `fold_goal` 读回同一个
    `verification` 状态；未验证的目标不会被当成已完成。
    """
    current = fold_goal(log.events)
    if current is None or current.id != goal_id or current.phase is not GoalPhase.COMPLETE:
        return
    service = SessionGoalService(log, clock=runtime.clock)
    state = VerificationState.VERIFIED if check.verified else VerificationState.UNVERIFIED
    try:
        service.record_verification(
            state=state,
            reason=check.reason,
            evidence=check.evidence,
            source=VerificationSource.PROGRAM,
        )
    except Exception:  # pragma: no cover - 记录失败不应打断收尾
        _LOGGER.warning(
            "driver could not persist verification for goal %s (session=%s)",
            goal_id,
            session_id,
            exc_info=True,
        )
        return
    await log.flush(durable=True)


async def _transition_goal(
    runtime: RoundRuntime,
    log: SessionLog,
    action: GoalAction,
    *,
    goal_id: str,
    blocker: str | None = None,
) -> None:
    current = fold_goal(log.events)
    if current is None or current.id != goal_id or current.phase is not GoalPhase.ACTIVE:
        return
    service = SessionGoalService(log, clock=runtime.clock)
    try:
        service.apply(
            action,
            blocker=blocker if action is GoalAction.BLOCK else None,
            revision=current.revision,
        )
    except GoalError as exc:
        _LOGGER.warning("driver could not apply %s to goal %s: %s", action, goal_id, exc.message)
        return
    await log.flush(durable=True)
