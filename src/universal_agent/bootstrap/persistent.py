"""持续任务驱动的装配层：发现目标 → 独占会话 → 落检查点 → 跑一轮 → 收敛状态。

分层位置说明了它和 `agent/runtime/task/driver.py` 的分工：

- `driver.py` 是**纯逻辑**（事件流进，判定出），可以在单元测试里穷举；
- 本文件负责"谁来写日志、什么时候写、写失败怎么办"：它必须经过宿主（`TaskHost`）
  拿到某个会话的**唯一写入权**，再调用纯逻辑，最后把状态变更落盘。

两个宿主：

- 服务进程里由 `interfaces/api/app.py` 提供宿主，复用常驻 Agent 与每会话锁——用户
  在界面上发消息与后台续跑走同一条串行通道，因此**同一个会话不会有两个执行者**；
- 不走 HTTP 时用 `RuntimeTaskHost`（单进程自持锁），给测试与嵌入式部署用。

一次驱动轮次的持久化顺序（崩在任何一步都能恢复）：

1. `goal/change`（operation=`round_start`，`rounds_started+1`，durable）——检查点；
2. 以 `developer` 消息（source=`driver`，`task_id=<goal id>`）落盘续跑指令；
3. turn 正常执行并收尾（`turn/end` durable）；
4. 按纯逻辑判定落 `block` / `pause` 或结束；结果通过 Runtime 通知总线路由给用户。

安全边界（与权限/审批同一条线，不另开旁路）：驱动轮次**不提升权限**——宿主传入的
档位只能比 `Settings.permission` 更严（统一走 `narrow_permission`）；遇到 ASK 且
没有审批器时由 ToolExecutor fail-closed；审批人沿用服务进程里的 `ApprovalBroker`
（等待/超时/拒绝都在日志里留痕，并由本轮判定落成明确阻塞原因）。服务重启后没有
可复用的历史批准：授权记忆按 turn 清空且只在内存里。

OS 级沙盒接入之前，后台轮次一律带**无人值守执行守卫**（`background=True`）：
即使 `Settings.permission=allow`，EXEC/DESTRUCTIVE 工具也不会自动执行——降级为
逐次人工确认（`must_confirm`），无审批人即拒绝。只有项目负责人显式开启
`UA_TASK_DRIVER_ALLOW_UNATTENDED_EXEC=1` 才放开这一限制。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from universal_agent.session.events import (
    SessionEvent,
    SessionEventType,
)
from universal_agent.session.goal import (
    SessionGoalService,
    fold_goal,
)
from universal_agent.session.log import SessionLog
from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.cancel import CancelCause
from universal_agent.kernel.goal import (
    GoalAction,
    GoalError,
    GoalPhase,
    VerificationSource,
    VerificationState,
)
from universal_agent.kernel.task import (
    PlanStepStatus,
    TaskActor,
    TaskRunState,
    TaskVerification,
)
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
from universal_agent.task.service import TaskNotifyPhase
from universal_agent.security.permission import (
    Approver,
    PermissionMode,
)

if TYPE_CHECKING:
    from universal_agent.bootstrap.application import Runtime

_LOGGER = logging.getLogger(__name__)

_DRIVER_STOP_WAIT_S = 10.0
# 这些运行态已经由结构化原因分类：没有新事件（子任务回传/审批释放）就不再空转。
# WAIT_INPUT（FIX-01）例外：有新用户输入时由 _unified_run_state_ready 恢复驱动。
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


def _workspace_for(log: SessionLog, runtime: Runtime) -> Path | None:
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


async def _settle_terminal_permissions(runtime: Runtime, task_id: str, task: Any) -> None:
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
                task_id, reason="unified task terminal settlement", actor="system"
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
    runtime: Runtime,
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
        (followup.reason if followup is not None else None)
        or verification.reason
        or "任务状态更新"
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
    runtime: Runtime | None = None,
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


def _proactive_claim_gate(runtime: Any) -> Callable[[Any], str | None]:
    """最终执行入口的认领证明门：主动认领未 BOUND 的任务不得派发。

    任务书（主动认领异常修复）要求「主动任务必须能够证明认领有效后才允许
    派发，不得仅依赖事后 pause() 成功」。task 域不能反向校验 proactive 域
    （那是逆流），所以这道门在组合根补齐——组合根看得见两边。判定只按
    `get_claim_by_task(task_id)` 是否存在认领记录：普通用户任务与合法
    Heartbeat 任务没有认领记录，直接放行，不受误伤。
    """
    from universal_agent.proactive.contracts import DecisionClaimStatus

    def gate(task: Any) -> str | None:
        engine = getattr(runtime, "proactive", None)
        if engine is None:
            return None
        claim = engine.store.get_claim_by_task(str(getattr(task, "id", "")))
        if claim is None:
            return None  # 无认领记录（普通用户任务 / Heartbeat / 历史任务）：不误伤
        if claim.status is not DecisionClaimStatus.BOUND:
            return f"proactive claim is {claim.status.value}; dispatch denied"
        return None

    return gate


def _planless_dispatch(
    service: Any,
    task_id: str,
    task: Any,
    log: SessionLog,
    reason: NoReadyReason,
    claim_block: Callable[[Any], str | None] | None = None,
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
        block = claim_block(task)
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
    runtime: Runtime,
    log: SessionLog,
    agent: Agent,
    task: object,
    session_id: str,
) -> RoundReport:
    """统一任务的一轮续跑：沿用同一个 Agent Loop，不新建规划器或执行器。

    程序只做三件事：算可执行步骤、注入必要状态、用实际证据推进步骤；
    理解、决策和工具调用仍由模型在既有 Loop 内完成。
    """
    service = runtime.unified_tasks
    task_id = str(getattr(task, "id", ""))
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
        service, task_id, workspace,
        runtime=runtime, session_id=session_id, events=log.events,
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
            service, task_id, current, log, reason, claim_block=_proactive_claim_gate(runtime)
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
        service, task_id, workspace,
        runtime=runtime, session_id=session_id, events=log.events,
    )
    if final_report is not None:
        return final_report
    service.set_run_state(task_id, TaskRunState.IDLE.value, reason="round finished")
    return RoundReport(
        True,
        detail=f"unified task {task_id}; advanced={','.join(advanced)}; progress={finished.progress}",
    )


async def execute_driven_round(
    *,
    runtime: Runtime,
    log: SessionLog,
    agent: Agent,
    bus: TypedEventBus,
    session_id: str,
) -> RoundReport:
    """在**已持有的会话独占权**内执行一轮后台续跑。

    若目标此刻不该被驱动（已被用户暂停/完成/清除、轮次预算用尽、还有未处理的
    入站消息），返回 `ran=False`——不做任何写入。
    """
    workspace = _workspace_for(log, runtime)
    assessment = assess_task(log.events, workspace=workspace)
    unified = runtime.unified_tasks.current_for_session(session_id)
    if assessment.status is not TaskStatus.ACTIVE and (
        unified is None or unified.status.value not in ("active", "blocked")
    ):
        detail = f"not drivable: {assessment.status}"
        return RoundReport(False, detail=detail)
    if assessment.status is not TaskStatus.ACTIVE:
        assert unified is not None
        return await execute_unified_task_round(
            runtime=runtime, log=log, agent=agent, task=unified, session_id=session_id
        )
    goal = assessment.goal
    if goal is None:
        return RoundReport(False, detail="no goal")
    if agent.status is not AgentStatus.IDLE:
        return RoundReport(False, detail="agent busy")
    if agent.inbox.pending() > 0:
        return RoundReport(False, detail="inbox has pending items")

    clock = runtime.clock
    now = clock.now().isoformat(timespec="seconds")
    recovery = recovery_notes(log.events)
    try:
        next_goal = begin_round(goal, now=now)
    except GoalError as exc:
        return RoundReport(False, detail=exc.message)

    # 1. 检查点先落盘：崩在轮中途，这一轮也已经计数。
    round_event = log.goal_change(next_goal, operation="round_start", turn=log.last_turn(), step=0)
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
    runtime: Runtime, task_id: str, state: str, *, reason: str = ""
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
    runtime: Runtime,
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
    runtime: Runtime,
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
    runtime: Runtime,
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


class RuntimeTaskHost:
    """不走 HTTP 服务的宿主：每个会话一把 asyncio 锁 + 一次性 Agent。

    单进程假设与 `Runtime.resume_session` 一致：本宿主拿锁之后不会再有第二个
    写入者；它不做跨进程文件锁（那是 GATE-5 的未批范围）。
    """

    def __init__(
        self,
        runtime: Runtime,
        *,
        approver: Approver | None = None,
        permission: PermissionMode | None = None,
    ) -> None:
        self._runtime = runtime
        self._approver = approver
        self._permission = permission
        self._locks: dict[str, asyncio.Lock] = {}
        self._active: dict[str, Agent] = {}

    @property
    def active_sessions(self) -> tuple[str, ...]:
        """当前持有锁并建有 Agent 的会话（只读视图）。"""
        return tuple(self._active)

    async def with_session(self, session_id: str, body: RoundBody) -> bool:
        lock = self._locks.setdefault(session_id, asyncio.Lock())
        if lock.locked():
            return False
        async with lock:
            log = await self._runtime.resume_session(session_id)
            bus = TypedEventBus()
            agent = self._runtime.agent(
                log,
                approver=self._approver,
                permission=self._permission,
                bus=bus,
                background=True,
            )
            self._active[session_id] = agent
            try:
                await body(log, agent, bus)
            finally:
                self._active.pop(session_id, None)
            await log.flush(durable=True)
        return True

    def cancel_active(
        self,
        session_id: str,
        *,
        cause: CancelCause = CancelCause.DISPOSED,
        reason: str | None = None,
    ) -> bool:
        agent = self._active.get(session_id)
        if agent is None:
            return False
        agent.cancel(cause, reason=reason)
        return True


class PersistentTaskDriver:
    """后台任务驱动：轮询所有会话，对"该继续干"的目标自动续跑。

    单一执行者原则：

    - 一个 Runtime 只应持有一个已启动的驱动器（`start()` 幂等）；
    - 同一会话同一时刻只允许一个在途轮次（`_inflight`）；
    - 真正写日志仍以宿主的每会话锁为准——所以即使驱动器与 HTTP 请求同时醒来，
      也只有一个能进。
    """

    def __init__(
        self,
        runtime: Runtime,
        host: TaskHost,
        *,
        poll_interval_s: float = 1.0,
        max_concurrent_rounds: int = 1,
    ) -> None:
        self._runtime = runtime
        self._host = host
        self._poll_interval_s = max(0.01, float(poll_interval_s))
        self._max_concurrent = max(1, int(max_concurrent_rounds))
        self._loop_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._stopping = False
        self._inflight: dict[str, asyncio.Task[RoundReport]] = {}
        self._reports: dict[str, RoundReport] = {}
        self._completed_rounds = 0
        # R04：启动补偿只做一次；通知态回写槽在此注册（终态任务也能按 id 写回）。
        self._notify_recovered = False
        notifications = getattr(runtime, "notifications", None)
        if notifications is not None:
            from universal_agent.notification.adapters import (
                mirror_task_notify_state,
            )

            register = getattr(notifications, "register_notify_state_sink", None)
            if register is not None:
                register(mirror_task_notify_state(runtime.unified_tasks))
        # 扫描串行化：即使有人并发调用 `sweep_once()`，同一会话也只会被启动一次。
        self._scan_lock = asyncio.Lock()

    # —— 只读视图 ——

    @property
    def reports(self) -> dict[str, RoundReport]:
        return dict(self._reports)

    @property
    def completed_rounds(self) -> int:
        return self._completed_rounds

    @property
    def inflight(self) -> tuple[str, ...]:
        return tuple(self._inflight)

    # —— 生命周期 ——

    def start(self) -> None:
        """启动轮询循环。幂等：重复调用不会造出第二个驱动器。"""
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._stopping = False
        self._stop_event.clear()
        self._loop_task = asyncio.create_task(self._loop(), name="task-driver")

    def begin_shutdown(self) -> None:
        """同步拒收新轮次：立即置停止标记并唤醒等待中的循环（不等待在途轮次）。

        `stop()` 会调用它；统一生命周期在 await 任何组件停止之前先调它，
        保证关闭窗口里扫描循环不会再开出新轮次。
        """
        self._stopping = True
        self._stop_event.set()

    async def stop(self) -> None:
        """停止驱动：不再开始新轮次，取消在途轮次（goal 保留 active 供重启续跑）。"""
        self.begin_shutdown()
        for session_id in list(self._inflight):
            self._host.cancel_active(
                session_id, cause=CancelCause.DISPOSED, reason="task driver stopping"
            )
        if self._inflight:
            tasks = list(self._inflight.values())
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), timeout=_DRIVER_STOP_WAIT_S
                )
            except TimeoutError:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            self._inflight.clear()
        if self._loop_task is not None:
            try:
                await asyncio.wait_for(self._loop_task, timeout=2.0)
            except (TimeoutError, asyncio.CancelledError):
                self._loop_task.cancel()
            self._loop_task = None

    # —— 扫描与执行 ——

    def _reap(self) -> None:
        for session_id in [sid for sid, task in self._inflight.items() if task.done()]:
            task = self._inflight.pop(session_id)
            if not task.cancelled():
                # 取走异常，避免 "Task exception was never retrieved"
                task.exception()

    async def sweep_once(self) -> list[str]:
        """扫描一遍，为可驱动的会话启动轮次任务；返回本次启动的会话 id。"""
        if self._stopping:
            return []
        async with self._scan_lock:
            self._reap()
            metas = await self._runtime.list_sessions()
            launched: list[str] = []
            for meta in metas:
                if len(self._inflight) >= self._max_concurrent:
                    break
                session_id = meta.session_id
                if session_id in self._inflight:
                    continue
                try:
                    log = await self._runtime.open_session(session_id)
                except Exception:
                    _LOGGER.warning(
                        "task driver skipped unreadable session %s", session_id, exc_info=True
                    )
                    continue
                assessment = assess_task(log.events, workspace=_workspace_for(log, self._runtime))
                unified = self._runtime.unified_tasks.current_for_session(session_id)
                unified_ready = (
                    unified is not None
                    and unified.status.value in ("active", "blocked")
                    and _unified_run_state_ready(self._runtime.unified_tasks, unified, log)
                )
                if not assessment.drivable and not unified_ready:
                    continue
                task = asyncio.create_task(
                    self._run_session(session_id), name=f"task-driver:{session_id}"
                )
                self._inflight[session_id] = task
                launched.append(session_id)
            return launched

    async def await_rounds(self) -> dict[str, RoundReport]:
        """等待当前所有在途轮次结束，返回这些会话的轮次报告（供测试/脚本使用）。"""
        session_ids = list(self._inflight)
        tasks = [self._inflight[sid] for sid in session_ids]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for sid in session_ids:
            self._inflight.pop(sid, None)
        return {sid: self._reports[sid] for sid in session_ids if sid in self._reports}

    async def _run_session(self, session_id: str) -> RoundReport:
        if self._stopping:
            # 任务已被调度但还没开始执行时驱动器就停了：不要再开新轮次。
            report = RoundReport(False, detail="driver stopping")
            self._reports[session_id] = report
            return report
        reports: list[RoundReport] = []

        async def body(log: SessionLog, agent: Agent, bus: TypedEventBus) -> None:
            report = await execute_driven_round(
                runtime=self._runtime,
                log=log,
                agent=agent,
                bus=bus,
                session_id=session_id,
            )
            reports.append(report)

        try:
            acquired = await self._host.with_session(session_id, body)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("task driver round failed (session=%s)", session_id)
            report = RoundReport(False, detail="driver error")
            self._reports[session_id] = report
            return report
        if not acquired:
            report = RoundReport(False, detail="session busy")
        elif reports:
            report = reports[-1]
        else:
            report = RoundReport(False, detail="no round executed")
        if report.ran:
            self._completed_rounds += 1
        self._reports[session_id] = report
        return report

    async def _recover_task_notifications(self) -> dict[str, int]:
        """R04 启动补偿：notify_state=SUBMITTED/FAILED 只补通知，不重跑业务。

        接在既有 `NotificationService.recover()/process_retries()` 之上：后者已由
        application 启动装配调用，负责重投已有通知记录；这里只补缺记录并回写四态。
        """
        notifications = getattr(self._runtime, "notifications", None)
        if notifications is None:
            return {}
        from universal_agent.notification.adapters import (
            recover_task_notifications,
        )

        return await recover_task_notifications(notifications, self._runtime.unified_tasks)

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                if not self._notify_recovered:
                    self._notify_recovered = True
                    await self._recover_task_notifications()
                self._reap()
                await self.sweep_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("task driver sweep failed")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._poll_interval_s)
            except TimeoutError:
                continue


__all__ = [
    "PersistentTaskDriver",
    "RoundReport",
    "RuntimeTaskHost",
    "TaskHost",
    "execute_driven_round",
    "execute_unified_task_round",
    "finalize_task_terminal",
]
