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

from universal_agent.agent.context.session.events import SessionEvent, SessionEventType
from universal_agent.agent.context.session.goal import SessionGoalService, fold_goal
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.intelligence.contracts.types import ToolResultMessage
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.cancel import CancelCause
from universal_agent.agent.kernel.types.goal import (
    GoalAction,
    GoalError,
    GoalPhase,
    VerificationState,
)
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentStatus
from universal_agent.agent.runtime.state.events import (
    EVENT_AGENT_TURN_STOPPING,
    EVENT_NOTICE,
    NoticeRaised,
    TurnStopDecision,
    TurnStopGate,
)
from universal_agent.agent.runtime.task.driver import (
    DRIVER_INBOX_SOURCE,
    ArtifactProbe,
    CompletionCheck,
    RoundDisposition,
    RoundFollowUp,
    TaskStatus,
    assess_task,
    begin_round,
    build_round_instruction,
    decide_after_round,
    recovery_notes,
)
from universal_agent.security.policy.permission import Approver, PermissionMode

if TYPE_CHECKING:
    from universal_agent.platform.bootstrap.application import Runtime

_LOGGER = logging.getLogger(__name__)

_DRIVER_STOP_WAIT_S = 10.0


@dataclass(frozen=True, slots=True)
class RoundReport:
    """一轮驱动的结果摘要（给测试、日志与后续接口用）。"""

    ran: bool
    disposition: RoundDisposition | None = None
    detail: str | None = None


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


def _artifact_probe_for(log: SessionLog) -> ArtifactProbe | None:
    """实际产物探针：核对"成功写入的文件"与工作区真实内容是否一致。

    只认明确的写文件工具调用（`write_file` 且成功返回），取每个路径最后一次成功写入的
    内容与磁盘实际内容比较：文件不存在或内容不符 → 核验不通过。它检查的是**实际产物**，
    不解析目标文本、不硬编码文件名或期望内容（适用范围有限：只覆盖通过 write_file
    写入的文件；其它副作用仍由执行证据核验）。
    """
    cwd = log.meta.cwd
    if not cwd:
        return None
    root = Path(cwd)

    def probe(events: Sequence[SessionEvent]) -> str | None:
        calls: dict[str, tuple[str, dict[str, Any]]] = {}
        order: list[str] = []
        results: dict[str, bool] = {}
        for event in events:
            if event.type is SessionEventType.TOOL_CALL:
                cid = event.data.get("tool_call_id")
                name = event.data.get("name")
                raw_args = event.data.get("arguments")
                if isinstance(cid, str) and isinstance(name, str):
                    args = raw_args if isinstance(raw_args, dict) else {}
                    calls[cid] = (name, args)
                    order.append(cid)
            elif event.type is SessionEventType.TOOL_RESULT:
                try:
                    message = event.message()
                except Exception:
                    continue
                if not isinstance(message, ToolResultMessage):
                    continue
                code = event.data.get("code")
                results[message.tool_call_id] = (not message.is_error) and (
                    code is None or code == "OK"
                )
        latest: dict[str, tuple[str, str]] = {}
        for cid in order:
            name, args = calls[cid]
            if name != "write_file" or not results.get(cid, False):
                continue
            path = args.get("path")
            content = args.get("content")
            if isinstance(path, str) and isinstance(content, str):
                latest[path] = (path, content)
        for path, expected in latest.values():
            try:
                target = (root / path).resolve()
                target.relative_to(root.resolve())
            except (OSError, ValueError):
                return f"写入路径 {path} 超出工作区"
            if not target.is_file():
                return f"目标文件 {path} 不存在"
            try:
                actual = target.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                return f"读取文件 {path} 失败（{type(exc).__name__}）"
            if actual != expected:
                return f"文件 {path} 的内容与成功写入记录不一致"
        return None

    return probe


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
    assessment = assess_task(log.events)
    if assessment.status is not TaskStatus.ACTIVE:
        return RoundReport(False, detail=f"not drivable: {assessment.status}")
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
        await _apply_followup(runtime, log, followup, goal_id=next_goal.id, session_id=session_id)
        return RoundReport(True, followup.disposition, followup.reason)

    # 3. 收尾判定并落状态（含实际产物核验）。
    followup = decide_after_round(
        log.events,
        round_start_seq=round_start_seq,
        goal_id=next_goal.id,
        artifact_probe=_artifact_probe_for(log),
    )
    await _apply_followup(runtime, log, followup, goal_id=next_goal.id, session_id=session_id)
    return RoundReport(True, followup.disposition, followup.reason)


async def _apply_followup(
    runtime: Runtime,
    log: SessionLog,
    followup: RoundFollowUp,
    *,
    goal_id: str,
    session_id: str,
) -> None:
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
            await bus.emit(EVENT_NOTICE, NoticeRaised(text=followup.notice, source="task"))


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

    async def stop(self) -> None:
        """停止驱动：不再开始新轮次，取消在途轮次（goal 保留 active 供重启续跑）。"""
        self._stopping = True
        self._stop_event.set()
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
                assessment = assess_task(log.events)
                if not assessment.drivable:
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

    async def _loop(self) -> None:
        while not self._stopping:
            try:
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
]
