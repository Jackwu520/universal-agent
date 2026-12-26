"""统一任务执行轮与终态链（R1-09：由 bootstrap/persistent.py 归位 task 域）。

按任务书决议把 execute_unified_task_round / execute_driven_round、派发门
（_planless_dispatch + 主动认领证明注入参数）、就绪判定、输入水位检查与
终态链（finalize_task_terminal / _finalize_unified_verification / 后续动作）
搬入 task 域：runtime 以 duck-typing 注入，claim 门由组合根以 claim_block
参数注入（task 域不 import bootstrap/proactive，bootstrap -> task 单向前向）。
函数体逐字搬移。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from universal_agent.agent.loop import (
    Agent,
    AgentStatus,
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
)
from universal_agent.session.events import (
    SessionEvent,
    SessionEventType,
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
from universal_agent.task.service import TaskNotifyPhase, UnifiedTaskService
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


async def _settle_terminal_permissions(runtime: RoundRuntime, task_id: str, task: Any) -> None:
    """结算剩余执行权限/审批/子任务；任何失败都只记日志，不回滚业务终态。

    调用方限制：`runtime.approvals.cancel_for_task_settlement` 是 B5 统一结算入口
    （内部复用 authorization.cancel_for_task）；`mark_task_terminal` 只接受
    cancelled/archived，completed 由 complete() 内的 A-2 terminal callback（同步版）
    登记，这里不重复调用，避免越界改授权服务。
    """
    approvals = getattr(runtime, "approvals", None)
    if approvals is not None:
        try:
            await approvals.cancel_for_task_settlement(
                task_id,
                reason="unified task terminal settlement",
                actor="system",
                # F-18：终态结算必须级联子代理登记处，只撤审批不会停止后台子代理。
                subagent_runs=getattr(runtime, "subagent_runs", None),
            )
        except Exception:
            _LOGGER.warning("terminal permission settlement failed for %s", task_id, exc_info=True)
    service = runtime.unified_tasks
    for child_id in task.links.child_ids:
        child = service.get(child_id)
        if child is None or str(child.status.value) in _TERMINAL_STATUSES:
            continue
        try:
            service.cancel(child_id, actor=TaskActor.SYSTEM, reason="parent reached terminal")
        except Exception:
            _LOGGER.warning("terminal child settlement failed for %s", child_id, exc_info=True)


async def finalize_task_terminal(
    runtime: RoundRuntime,
    task_id: str,
    verification: TaskVerification,
    followup: RoundFollowUp | None = None,
    *,
    session_id: str | None = None,
    event_seq: int | None = None,
) -> RoundReport:
    """统一终态链路（唯一入口）：业务→核验→run_state→权限结算→通知→回写→独立恢复。

    ①complete() 持久化业务状态并同时持久化核验结果（②）；③set_run_state(DONE)；
    ④结算剩余权限/审批/子任务；⑤⑥emit_task_notice 先持久化通知再投递；
    ⑦按稳定 task_id 回写 notify_state 四态；⑧投递失败只登记 FAILED，由既有
    NotificationService.recover()/process_retries() 独立重试，绝不重跑业务。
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

    service.complete(task_id, verification)  # ①② 业务状态 + 核验结果
    service.set_run_state(task_id, TaskRunState.DONE.value, reason="terminal")  # ③
    await _settle_terminal_permissions(runtime, task_id, task)  # ④

    state = TaskNotifyPhase.NONE.value
    note: Any | None = None
    notice_type = _terminal_notice_type(disposition)
    notifications = getattr(runtime, "notifications", None)
    if notifications is not None and notice_type is not None:
        from universal_agent.notification.adapters import emit_task_notice
        from universal_agent.notification.service import (
            notify_phase_from_notification,
        )

        try:
            note = await emit_task_notice(
                notifications,
                task_id=task_id,  # 稳定 task_id：Goal 与 UnifiedTask 共用同一去重身份
                session_id=sid,
                type_=notice_type,
                title=f"任务{notice_type.value}",
                body=(followup.notice if followup is not None else None) or reason,
                requirements_version=task.requirements_version,
                event_seq=event_seq or task.revision,
            )
            if note is not None:
                state = notify_phase_from_notification(note)
            else:
                # 去重命中：按已有通知回写当前四态，不能写 NONE 抹掉已投递事实。
                existing = notifications.list_for_task(task_id)
                state = (
                    notify_phase_from_notification(existing[-1])
                    if existing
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
) -> str | None:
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
    seq = log.events[-1].seq if log.events else 0
    try:
        service.record_dispatch(task_id, prefix, event_seq=seq)
    except (AttributeError, TypeError):
        pass
    return build(task)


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
    # FIX-04：统一派发入口的认领证明门——先于 activate / agent.send / 派发水位
    # 更新。首次无计划派发、DAG ready 步骤派发、重规划派发与后台恢复续跑全部
    # 经过本入口，一处校验覆盖全部派发路径；组合根以 claim_block 注入判定。
    if claim_block is not None:
        try:
            subject = service.get(task_id) or task
        except (AttributeError, TypeError):  # 兼容旧 service 桩
            subject = task
        block = claim_block(subject, session_id)
        if block is not None:
            # 保守阻断：不激活、不派发、不写派发水位。已处于可执行态的任务
            # 统一裁决为暂停（与组合根 _suspend_uncommitted_claim_task 同规则，
            # 防扫描循环空转）；pause 失败不影响本轮拒绝，下一轮再次拦截。
            status_value = getattr(getattr(subject, "status", None), "value", "")
            if status_value in ("active", "blocked"):
                try:
                    service.pause(
                        task_id,
                        actor=TaskActor.SYSTEM,
                        reason=f"proactive claim gate: {block}",
                    )
                except Exception:
                    _LOGGER.warning("claim gate: pause failed for %s (block=%s)", task_id, block)
            service.set_run_state(
                task_id, TaskRunState.BLOCKED.value, reason=f"proactive claim gate: {block}"
            )
            return RoundReport(False, detail=block)
    workspace = _workspace_for(log, runtime)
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
    dispatch: str | None = None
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
            state = (
                TaskRunState.WAIT_INPUT.value
                if reason in (NoReadyReason.MISSING_INPUT, NoReadyReason.PLAN_INVALID)
                and dispatched_before
                else reason.value
            )
            service.set_run_state(task_id, state, reason=detail)
            return RoundReport(False, detail=detail, no_ready_reason=reason)
        service.set_run_state(
            task_id, TaskRunState.RUNNING.value, reason="planless dispatch to agent loop"
        )
        agent.send(dispatch, source=DRIVER_INBOX_SOURCE, task_id=task_id)
    else:
        service.set_run_state(task_id, TaskRunState.RUNNING.value, reason=f"ready={len(ready)}")
        lines = [f"统一任务 {task_id}：{current.brief.objective}"]
        lines.append("可执行步骤：" + "、".join(f"{step.id} {step.title}" for step in ready))
        if current.failures:
            lines.append(f"上一轮阻塞：{current.failures[-1]}")
        if current.stage_results:
            lines.append("近期步骤结果：" + "；".join(current.stage_results[-3:]))
        agent.send("\n".join(lines), source=DRIVER_INBOX_SOURCE, task_id=task_id)
    try:
        await agent.run_turn()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # 与 Goal 路径一致：异常不空转
        return RoundReport(True, detail=f"unified round crashed: {type(exc).__name__}")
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

    若目标此刻不该被驱动（已被用户暂停/完成/清除、轮次预算用尽、还有未处理的
    入站消息），返回 `ran=False`——不做任何写入。
    """
    workspace = _workspace_for(log, runtime)
    assessment = assess_task(
        log.events, workspace=workspace, shell_sandbox=shell_sandbox_of(runtime)
    )
    unified = runtime.unified_tasks.current_for_session(session_id)
    if assessment.status is not TaskStatus.ACTIVE and (
        unified is None or unified.status.value not in ("active", "blocked")
    ):
        detail = f"not drivable: {assessment.status}"
        return RoundReport(False, detail=detail)
    if assessment.status is not TaskStatus.ACTIVE:
        assert unified is not None
        return await execute_unified_task_round(
            runtime=runtime,
            log=log,
            agent=agent,
            task=unified,
            session_id=session_id,
            claim_block=claim_block,
        )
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

    # 1. 检查点先落盘：崩在轮中途，这一轮也已经计数。
    await log.flush(durable=True)
    round_start_seq = round_event.seq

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
            task_id=unified.id if unified is not None else None,
            event_seq=round_start_seq,
        )
        return RoundReport(True, followup.disposition, followup.reason)

    # 3. 收尾判定并落状态（按权威验收条件核验实际环境）。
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
        task_id=unified.id if unified is not None else None,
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


# COMPLETE_UNVERIFIED 是"模型声明完成但核验失败"，业务并未终态，
# 只走通知（TASK_FAILED），不进入最终结算；真正的终态只有 COMPLETE。
_TERMINAL_FOLLOWUPS = frozenset({RoundDisposition.COMPLETE})


async def _apply_followup(
    runtime: RoundRuntime,
    log: SessionLog,
    followup: RoundFollowUp,
    *,
    goal_id: str,
    session_id: str,
    task_id: str | None = None,
    event_seq: int | None = None,
) -> None:
    """目标轮次收尾：Goal 状态迁移照旧；统一任务终态走完整终态链路。"""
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
    service = runtime.unified_tasks
    unified = service.get(task_id) if task_id else None
    if (
        unified is not None
        and followup.disposition in _TERMINAL_FOLLOWUPS
        and followup.verification is not None
        and followup.verification.verified
    ):
        # 同一会话 Goal 与 UnifiedTask 并存时，统一任务终态只走这一条链路：
        # 以稳定 task_id 发一次通知，避免 Goal 路径再发一条重复完成通知。
        # 无核验结论/核验失败时不结算，防止"模型声明完成"被当成终态。
        check = followup.verification
        verification = TaskVerification(
            verified=bool(check and check.verified),
            reason=(check.reason if check else None) or followup.reason or "",
            evidence=check.evidence if check else (),
            source=TaskActor.SYSTEM,
        )
        await finalize_task_terminal(
            runtime,
            unified.id,
            verification,
            followup,
            session_id=session_id,
            event_seq=event_seq,
        )
        return

    notify_state = TaskNotifyPhase.NONE.value
    if followup.notice:
        bus = runtime.notice_bus
        if bus is not None:
            try:
                # 只喂既有 /notices SSE；bridge 已跳过 source="task"，不会再建统一通知。
                await bus.emit(EVENT_NOTICE, NoticeRaised(text=followup.notice, source="task"))
                notify_state = TaskNotifyPhase.SUBMITTED.value
            except Exception:
                notify_state = TaskNotifyPhase.FAILED.value
                _LOGGER.warning("notice bus emit failed for session %s", session_id, exc_info=True)

    find = getattr(service, "find_for_session", None)
    found = find(session_id) if find is not None else None
    canonical_id = task_id or (found.id if found is not None else goal_id)
    req_version = found.requirements_version if found is not None else None
    notifications = getattr(runtime, "notifications", None)
    note: Any | None = None
    if notifications is not None:
        from universal_agent.notification.adapters import emit_task_notice

        task_notice_type = _terminal_notice_type(followup.disposition)
        if task_notice_type is not None:
            try:
                note = await emit_task_notice(
                    notifications,
                    task_id=canonical_id,
                    session_id=session_id,
                    type_=task_notice_type,
                    title=f"任务{task_notice_type.value}",
                    body=followup.notice or followup.reason or "任务状态更新",
                    requirements_version=req_version,
                    event_seq=event_seq,
                )
                if note is not None:
                    notify_state = TaskNotifyPhase.SUBMITTED.value
            except Exception:
                notify_state = TaskNotifyPhase.FAILED.value
                _LOGGER.warning("task notice failed for session %s", session_id, exc_info=True)
    if note is not None:
        from universal_agent.notification.service import (
            notify_phase_from_notification,
        )

        notify_state = notify_phase_from_notification(note)
    _record_notify_state(runtime, canonical_id, notify_state, reason=followup.reason or "")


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
