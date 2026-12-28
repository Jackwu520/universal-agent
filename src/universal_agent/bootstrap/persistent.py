"""持续任务驱动的装配层：发现目标 → 独占会话 → 落检查点 → 跑一轮 → 收敛状态。

分层位置说明了它和 `task/driver.py` 的分工：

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
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from universal_agent.agent.loop import (
    Agent,
)
from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.cancel import CancelCause
from universal_agent.kernel.task import (
    TaskRunState,
)
from universal_agent.security.permission import (
    Approver,
    PermissionMode,
)
from universal_agent.session.log import SessionLog
from universal_agent.task.driver import (
    assess_task,
)
from universal_agent.task.rounds import (
    RoundBody,
    RoundReport,
    TaskHost,
    _unified_run_state_ready,
    _workspace_for,
    bound_task_for_session,
    execute_driven_round,
    execute_unified_task_round,
    finalize_task_terminal,
    reconcile_terminal_settlements,
)
from universal_agent.task.verification import shell_sandbox_of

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


def _proactive_claim_gate(runtime: Any) -> Callable[[Any, str], str | None]:
    """统一执行入口的认领证明门（FIX-04；FINAL-01 改为任务自身归属判定）。

    判定依据 = **任务自身持久化的主动认领归属**（`task.links.proactive_claim_id`，
    由组合根在决策创建任务时程序写入并随任务持久化）**或** 可信来源
    （`task.source == PROACTIVE`，兼容更早的历史任务）：

    - 收口轮发现：生产链路上经主动认知决策创建的任务 source 是 `SCHEDULE`
      （bootstrap/application `_claim_and_ensure`），旧逻辑只按 source 判定
      会让这些任务绕过认领门；FINAL-01 进一步指出：仅靠「认领记录是否存在」
      反推任务性质也不可靠——ProactiveStore 有界清理（max_claims 淘汰最早
      记录）、记录丢失或引擎关闭都会让需要认领的任务失去约束。因此归属
      **钉在任务上**：字段非空的任务无论记录是否还在，都必须证明认领有效；
    - 记录按 task_id 命中而任务缺归属字段（历史任务/幂等重放）时，门内
      自愈恢复归属（`unified_tasks.attach_proactive_claim`，程序写入、幂等
      持久化）；自愈失败则保守拒绝；
    - 归属字段非空的任务：引擎缺失（主动服务关闭）、记录缺失/淘汰、记录
      与归属不一致、认领未 BOUND、绑定到别的会话、或决策当前不可执行
      （撤销/失效/版本不一致，由 `engine.should_execute` 复核）——一律以
      明确原因保守阻断，绝不降级为普通任务；
    - 心跳长期关注任务（用户经 API 创建，source=SCHEDULE、不持有归属）与
      普通 USER/MODEL/SUBAGENT 任务直接放行，不受误伤。

    校验位于 activate / agent.send / 派发水位更新之前；阻断后的统一裁决
    （暂停可执行态任务、落 BLOCKED 运行态）在 task/rounds 的入口处执行。
    """
    from universal_agent.kernel.task import TaskSource
    from universal_agent.proactive.contracts import DecisionClaimStatus
    from universal_agent.task.service import TaskManagementError

    def gate(task: Any, session_id: str) -> str | None:
        engine = getattr(runtime, "proactive", None)
        task_id = str(getattr(task, "id", ""))
        links = getattr(task, "links", None)
        claim_ref = getattr(links, "proactive_claim_id", None) if links is not None else None
        claim = engine.store.get_claim_by_task(task_id) if engine is not None else None
        if claim_ref is None and claim is not None:
            # 历史自愈：记录命中但任务缺归属字段 → 恢复归属（幂等持久化）。
            # 引擎在场时记录通常仍在（有界清理只压最旧），这是旧任务收编的主路径。
            attach = getattr(
                getattr(runtime, "unified_tasks", None), "attach_proactive_claim", None
            )
            if attach is None:
                return "proactive claim ownership cannot be restored; dispatch denied"
            try:
                attach(task_id, claim.claim_id)
            except (OSError, ValueError, TypeError, TaskManagementError):
                return "proactive claim ownership could not be restored; dispatch denied"
            claim_ref = claim.claim_id
        is_proactive = getattr(task, "source", None) is TaskSource.PROACTIVE
        if not is_proactive and claim_ref is None:
            return None
        if engine is None:
            return (
                f"proactive task holds claim {claim_ref!r} but the proactive "
                "engine is unavailable; dispatch denied"
            )
        if claim is None:
            return (
                f"proactive task holds claim {claim_ref!r} but no matching claim "
                "record exists; dispatch denied"
            )
        if claim_ref is not None and claim.claim_id != claim_ref:
            return "proactive claim record does not match the task ownership; dispatch denied"
        if claim.status is not DecisionClaimStatus.BOUND:
            return f"proactive claim is {claim.status.value}; dispatch denied"
        if claim.session_id and session_id and claim.session_id != session_id:
            return "proactive claim is bound to another session; dispatch denied"
        trigger = engine.trigger_store.get_trigger(claim.trigger_id)
        if trigger is None:
            return "proactive claim trigger is missing; dispatch denied"
        allowed, reason, _ = engine.should_execute(trigger)
        if not allowed:
            return f"proactive decision no longer executable: {reason}"
        return None

    return gate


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
            # 后台恢复必须与会话绑定同一执行根；否则写入/验收会落到当前全局项目。
            from universal_agent.bootstrap.application import WorkspaceBindingError

            try:
                self._runtime.ensure_session_workspace(
                    session_id, getattr(log, "meta", None), rebind=True
                )
            except WorkspaceBindingError:
                _LOGGER.warning("后台会话工作区绑定冲突，拒绝执行（session=%s）", session_id)
                raise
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
            from universal_agent.notification.recovery import (
                mirror_task_notify_state,
            )

            notifications.register_notify_state_sink(
                mirror_task_notify_state(runtime.unified_tasks)
            )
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
                unified = bound_task_for_session(self._runtime.unified_tasks, session_id)
                if unified is not None:
                    # 绑定正式任务的会话只走统一任务链（正式任务唯一权威）：
                    # PAUSED/BLOCKED(运行态未就绪)/PENDING/终态都不启动驱动，也不退回 Goal。
                    drivable = unified.status.value in ("active", "blocked") and (
                        _unified_run_state_ready(self._runtime.unified_tasks, unified, log)
                    )
                else:
                    assessment = assess_task(
                        log.events,
                        workspace=_workspace_for(log, self._runtime),
                        shell_sandbox=shell_sandbox_of(self._runtime),
                    )
                    drivable = assessment.drivable
                if not drivable:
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
                claim_block=_proactive_claim_gate(self._runtime),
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
        from universal_agent.notification.recovery import (
            recover_task_notifications,
        )

        return await recover_task_notifications(notifications, self._runtime.unified_tasks)

    async def _recover_terminal_settlements(self) -> dict[str, int]:
        """R01 启动补偿：终态已落盘但权限/子任务结算未完成的只补幂等结算。

        与 `_recover_task_notifications` 分开执行：通知恢复不覆盖完整终态结算，
        结算失败也不阻止随后的通知补发（两者各自幂等、各自重试）。
        """
        return await reconcile_terminal_settlements(self._runtime)

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                if not self._notify_recovered:
                    self._notify_recovered = True
                    await self._recover_terminal_settlements()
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
