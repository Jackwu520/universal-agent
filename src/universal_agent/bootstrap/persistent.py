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
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from universal_agent.agent.loop import (
    Agent,
)
from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.cancel import CancelCause
from universal_agent.security.permission import (
    Approver,
    PermissionMode,
)
from universal_agent.session.log import SessionLog
from universal_agent.task.rounds import (
    RoundBody,
    RoundReport,
    TaskHost,
    _drive_round,
    _round_target,
    _RoundTarget,
    execute_driven_round,
    execute_unified_task_round,
    finalize_task_terminal,
    reconcile_terminal_settlements,
)

if TYPE_CHECKING:
    from universal_agent.bootstrap.application import Runtime

_LOGGER = logging.getLogger(__name__)

_DRIVER_STOP_WAIT_S = 10.0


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


@dataclass(slots=True)
class _ScheduledRound:
    target: _RoundTarget
    task: asyncio.Task[RoundReport] = field(init=False)
    prevented: bool = False


@dataclass(frozen=True, slots=True)
class _StopRequest:
    target: _RoundTarget | None
    signalled: bool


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
        # 会话按创建时间倒序排列；不能让总是忙或在宿主恢复时失败的队首独占槽位。
        self._scan_after: str | None = None
        self._inflight: dict[str, _ScheduledRound] = {}
        self._stopping_sessions: dict[str, int] = {}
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
        return tuple(sid for sid, entry in self._inflight.items() if not entry.task.done())

    @contextmanager
    def request_user_stop(self, session_id: str, reason: str) -> Iterator[_StopRequest]:
        """同步截住这一代；等调用方完成业务暂停再允许扫描，不等非重入会话锁。"""
        pending = self._stopping_sessions
        pending[session_id] = pending.get(session_id, 0) + 1
        try:
            entry = self._inflight.get(session_id)
            if entry is None or entry.task.done():
                yield _StopRequest(None, False)
                return
            # 在途包括刚排队和正在恢复常驻会话，只有宿主知道是否已取得执行权。
            signalled = not entry.prevented and self._host.cancel_active(
                session_id, cause=CancelCause.USER, reason=reason
            )
            if not signalled:
                entry.prevented = True
            yield _StopRequest(entry.target, signalled)
        finally:
            pending[session_id] -= 1
            if not pending[session_id]:
                del pending[session_id]

    # —— 生命周期 ——

    def start(self) -> None:
        """启动轮询循环。幂等：重复调用不会造出第二个驱动器。"""
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._stop_event.clear()
        self._loop_task = asyncio.create_task(self._loop(), name="task-driver")

    def begin_shutdown(self) -> None:
        """同步拒收新轮次：立即置停止标记并唤醒等待中的循环（不等待在途轮次）。

        `stop()` 会调用它；统一生命周期在 await 任何组件停止之前先调它，
        保证关闭窗口里扫描循环不会再开出新轮次。
        """
        self._stop_event.set()

    async def stop(self) -> None:
        """停止驱动：不再开始新轮次，取消在途轮次（goal 保留 active 供重启续跑）。"""
        self.begin_shutdown()
        for session_id in self.inflight:
            self._host.cancel_active(
                session_id, cause=CancelCause.DISPOSED, reason="task driver stopping"
            )
        if self._inflight:
            tasks = [entry.task for entry in self._inflight.values()]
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
        for session_id, entry in list(self._inflight.items()):
            if not entry.task.done():
                continue
            del self._inflight[session_id]
            if not entry.task.cancelled():
                # 取走异常，避免 "Task exception was never retrieved"
                entry.task.exception()

    async def sweep_once(self) -> list[str]:
        """扫描一遍，为可驱动的会话启动轮次任务；返回本次启动的会话 id。"""
        if self._stop_event.is_set():
            return []
        async with self._scan_lock:
            self._reap()
            metas = await self._runtime.list_sessions()
            launched: list[str] = []
            first = next(
                (i + 1 for i, meta in enumerate(metas) if meta.session_id == self._scan_after),
                0,
            )
            for offset in range(len(metas)):
                if self._stop_event.is_set() or len(self._inflight) >= self._max_concurrent:
                    break
                meta = metas[(first + offset) % len(metas)]
                session_id = meta.session_id
                if session_id in self._inflight or session_id in self._stopping_sessions:
                    continue
                try:
                    # 冷归档不反复读取完整归档和会话日志；open_session 让出后还要重查。
                    if self._runtime.unified_tasks.archive_blocks_dispatch(session_id):
                        continue
                    log = await self._runtime.open_session(session_id)
                    target = _round_target(self._runtime, log, session_id)
                except Exception as exc:
                    _LOGGER.warning(
                        "task driver skipped session %s (%s)", session_id, type(exc).__name__
                    )
                    continue
                if self._stop_event.is_set():
                    break
                if target is None or session_id in self._stopping_sessions:
                    continue
                entry = _ScheduledRound(target)
                entry.task = asyncio.create_task(
                    self._run_session(entry), name=f"task-driver:{session_id}"
                )
                self._inflight[session_id] = entry
                self._scan_after = session_id
                launched.append(session_id)
            return launched

    async def await_rounds(self) -> dict[str, RoundReport]:
        """等待当前所有在途轮次结束，返回这些会话的轮次报告（供测试/脚本使用）。"""
        entries = self._inflight.copy()
        results = await asyncio.gather(
            *(entry.task for entry in entries.values()), return_exceptions=True
        )
        reports = {}
        for (sid, entry), result in zip(entries.items(), results, strict=True):
            if self._inflight.get(sid) is entry:
                del self._inflight[sid]
            if isinstance(result, RoundReport):
                reports[sid] = result
        return reports

    async def _run_session(self, entry: _ScheduledRound) -> RoundReport:
        target = entry.target
        session_id = target.session_id
        if entry.prevented or self._stop_event.is_set():
            # 任务已被调度但还没开始执行时驱动器就停了：不要再开新轮次。
            report = RoundReport(
                False, detail="user stop before dispatch" if entry.prevented else "driver stopping"
            )
            self._reports[session_id] = report
            return report
        reports: list[RoundReport] = []

        async def body(log: SessionLog, agent: Agent, bus: TypedEventBus) -> None:
            if entry.prevented:
                reports.append(RoundReport(False, detail="user stop before dispatch"))
                return
            # 两个宿主都在持锁后调用 body。单次解析对应目标，失配不改派。
            report = await _drive_round(
                expected=target,
                stopping=self._stop_event.is_set,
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
            # 同时遇到忙锁和明确阻发时保留用户这一代的停止原因。
            report = RoundReport(
                False, detail="user stop before dispatch" if entry.prevented else "session busy"
            )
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
        tasks = self._runtime.unified_tasks
        terminal_statuses = {"completed", "cancelled", "archived"}
        for task in tasks.list_tasks():
            if (
                task.status.value in terminal_statuses
                and task.notify_state == "pending"
                and not task.settlement_pending
            ):
                # Preserve legacy settlement work before notification recovery can
                # advance notify_state. Reuse the existing durable marker.
                tasks.set_settlement_pending(
                    task.id, True, reason="startup legacy terminal settlement pending"
                )
        result = await reconcile_terminal_settlements(self._runtime)
        if any(
            task.status.value in terminal_statuses and task.settlement_pending
            for task in tasks.list_tasks()
        ):
            # Reconciliation deliberately catches per-task failures. A normal
            # return therefore does not prove that all settlements completed.
            raise RuntimeError("terminal task settlements remain pending")
        return result

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if not self._notify_recovered:
                    recovered = True
                    for recover in (
                        self._recover_terminal_settlements,
                        self._recover_task_notifications,
                    ):
                        try:
                            await recover()
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            recovered = False
                            _LOGGER.exception(
                                "task driver startup recovery failed: %s", recover.__name__
                            )
                    # Both phases are idempotent; retry incomplete recovery on the next scan.
                    # A failure must not block the other phase or the normal task sweep.
                    self._notify_recovered = recovered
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
