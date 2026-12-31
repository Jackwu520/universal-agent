"""统一审批接线：把持久化审批凭据接到现有 Approver 与统一任务步骤。

`ToolExecutor` 只认识 `Approver.approve`；这里让它调用 `AuthorizationService`
创建/复用审批记录，等待来自可信用户入口的答复，并把结果同步回任务步骤。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from universal_agent.kernel.cancel import CancelCause, Cancelled, CancelToken
from universal_agent.security.contracts import (
    ApprovalDecisionScope,
    ApprovalRecord,
    ApprovalStatus,
    RiskLevel,
)
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
)
from universal_agent.security.service import AuthorizationService
from universal_agent.task.service import UnifiedTaskService

_LOGGER = logging.getLogger(__name__)


class _TaskApprovalUnavailable(Exception):
    """派发身份失配或新轮预算不足；保留原审批供用户核对、拒绝。"""


@dataclass(slots=True)
class _ApprovalWaiter:
    ready: asyncio.Future[ApprovalOutcome]
    deadline: float
    owner: _DriverWaiters | None
    # 授权已提交不等于任务步骤已经释放。只供已停止的执行者记录真实决定。
    committed: ApprovalOutcome | None = None
    scheduled_request: ApprovalRequest | None = None


@dataclass(slots=True)
class _DriverWaiters:
    stopped: asyncio.Future[CancelToken]
    ids: set[str] = field(default_factory=set)

    def check(self) -> None:
        if self.stopped.done():
            raise Cancelled(self.stopped.result())


class UnifiedApprovalBroker:
    """进程内等待 + 持久化事实源；重启后新 turn 会重新挂上等待。"""

    def __init__(
        self,
        service: AuthorizationService,
        *,
        tasks: UnifiedTaskService | None = None,
        on_resume_needed: Any = None,
        on_approval_event: Any = None,
        claim_block: Callable[[Any, str], str | None] | None = None,
    ) -> None:
        self._service = service
        self._tasks = tasks
        self._claim_block = claim_block
        self._waiting: dict[str, _ApprovalWaiter] = {}
        self._inflight: set[
            tuple[str, tuple[str | None, str | None, str | None, bool, str, str | None]]
        ] = set()
        self._detached: dict[str, asyncio.TimerHandle] = {}
        self._settling: set[asyncio.Task[None]] = set()
        self._drivers: dict[str, _DriverWaiters] = {}
        self._driver: ContextVar[_DriverWaiters | None] = ContextVar("driver_waiters", default=None)
        self._pending_event = asyncio.Event()
        self.scheduled_valid: Callable[[ApprovalRecord], bool] | None = None
        # FIX-03：重启后批准原审批时没有 in-process future 可唤醒，由这个回调
        # 触发自动续跑（复用统一任务/PersistentTaskDriver）。
        self._on_resume_needed = on_resume_needed
        # TASK-09：审批请求/状态变化 → 统一通知的回调（由 bootstrap 注入）。
        # 签名 (record, event_kind) -> None（可 await）；通知失败不影响审批主流程。
        self._on_approval_event = on_approval_event

    async def _notify(self, record: Any, kind: str) -> None:
        if self._on_approval_event is None:
            return
        try:
            result = self._on_approval_event(record, kind)
            if inspect.isawaitable(result):
                await result
        except Exception:
            # 通知是旁路，失败不能影响审批/执行主流程。
            _LOGGER.exception("approval notification hook failed")

    @property
    def service(self) -> AuthorizationService:
        return self._service

    @contextmanager
    def driver_round(self, session_id: str) -> Iterator[None]:
        """宿主持锁期间的审批归属；wait_for 创建的子协程也继承本代标识。"""
        owner = _DriverWaiters(asyncio.get_running_loop().create_future())
        self._drivers[session_id] = owner
        token = self._driver.set(owner)
        try:
            yield
        finally:
            self._driver.reset(token)
            if self._drivers.get(session_id) is owner:
                del self._drivers[session_id]

    def stop_driver_waiters(self, session_id: str, token: CancelToken) -> tuple[str, ...]:
        """本轮退出等待与是否赢得拒绝是两件事；过期、通知阻塞和保存失败也能退出。"""
        owner = self._drivers.get(session_id)
        if owner is None or not token.cancelled:
            return ()
        if not owner.stopped.done():
            owner.stopped.set_result(token)
        return tuple(sorted(owner.ids))

    def _forget_timer(self, approval_id: str) -> None:
        timer = self._detached.pop(approval_id, None)
        if timer is not None:
            timer.cancel()

    def _watch_detached(self, approval_id: str, deadline: float) -> None:
        """取消等待不代表拒绝。原截止到达时，即使无人访问页面也要精确释放步骤。"""
        loop = asyncio.get_running_loop()

        async def settle() -> None:
            try:
                if self._detached.get(approval_id) is not timer:
                    return
                expired = await self._service.expire_approval(approval_id, wait_elapsed=True)
                if expired is not None:
                    self._finish_expiry(expired)
            except Exception:
                _LOGGER.exception("detached approval expiry requires review: %s", approval_id)
            finally:
                if self._detached.get(approval_id) is timer:
                    self._forget_timer(approval_id)

        def on_deadline() -> None:
            if loop.time() < deadline:
                self._watch_detached(approval_id, deadline)
                return
            job = loop.create_task(settle())
            self._settling.add(job)
            job.add_done_callback(self._settling.discard)

        self._forget_timer(approval_id)
        timer = loop.call_at(deadline, on_deadline)
        self._detached[approval_id] = timer

    def _finish_expiry(self, record: ApprovalRecord) -> None:
        """仅处理锁内实际保存的过期；不是用户拒绝，不授予凭据或触发恢复。"""
        self._forget_timer(record.id)
        waiter = self._waiting.get(record.id)
        if waiter is not None and not waiter.ready.done():
            waiter.ready.set_result(
                ApprovalOutcome(approved=False, note="approval timed out", blocked_by="expired")
            )
        if self._tasks is not None and record.task_id is not None:
            self._tasks.release_step_approval(
                record.id, task_id=record.task_id, approved=False, reason="approval timed out"
            )

    def _scheduled_waiter_valid(self, record: ApprovalRecord, waiter: _ApprovalWaiter) -> bool:
        request = waiter.scheduled_request
        return bool(
            request
            and self._service.scheduled_grants_valid(request, record)
            and (self.scheduled_valid is None or self.scheduled_valid(record))
        )

    async def _wait_for_decision(
        self,
        record: ApprovalRecord,
        waiter: _ApprovalWaiter,
    ) -> ApprovalOutcome:
        # 通知不是决定的前置条件。中止只管本次等待，不能让另一端的已批变成拒绝。
        loop = asyncio.get_running_loop()
        owner, deadline = waiter.owner, waiter.deadline
        notice = asyncio.create_task(self._notify(record, "requested"))
        try:
            while not waiter.ready.done():
                remaining = max(0, deadline - loop.time())
                # 仅定时审批需在等批期间感知暂停、换根、会话失权；普通审批仍一次等到期。
                if record.schedule_trigger_id:
                    if not self._scheduled_waiter_valid(record, waiter):
                        await self._service.cancel_detached_prompt(record.id)
                        return ApprovalOutcome(
                            approved=False,
                            note="scheduled turn invalidated",
                            blocked_by="unconfirmed",
                        )
                    remaining = min(remaining, 0.5)
                done, _ = await asyncio.wait(
                    (waiter.ready, owner.stopped) if owner else (waiter.ready,),
                    return_when=asyncio.FIRST_COMPLETED,
                    timeout=remaining,
                )
                if done or loop.time() >= deadline:
                    break
            if owner and owner.stopped.done() and waiter.committed is None:
                owner.check()
            if waiter.ready.done():
                return waiter.ready.result()
            if owner and owner.stopped.done() and waiter.committed is not None:
                return waiter.committed
            expired = await self._service.expire_approval(record.id, wait_elapsed=True)
            if expired is not None:
                self._finish_expiry(expired)
            if waiter.ready.done():
                return waiter.ready.result()
            return ApprovalOutcome(
                approved=False,
                note="approval not confirmed before timeout",
                blocked_by="unconfirmed",
            )
        except asyncio.CancelledError:
            # 执行器 wait_for 也可能先到达同一截止点。页面断开或停机的取消不当超时。
            if loop.time() >= deadline:
                expired = await self._service.expire_approval(record.id, wait_elapsed=True)
                if expired is not None:
                    self._finish_expiry(expired)
            raise
        finally:
            if not notice.done():
                notice.cancel()
            await asyncio.gather(notice, return_exceptions=True)

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        owner = self._driver.get()
        if owner is not self._drivers.get(request.session_id):
            owner = None
        if owner is not None:
            owner.check()
        risk = (
            RiskLevel(request.risk)
            if request.risk in {item.value for item in RiskLevel}
            else self._service.classify(request.tool, request.danger, request.arguments)
        )
        task_id = request.task_id
        # 挂步会递增任务修订。不能因此给仍在等待的同一操作再开一张审批单，
        # 也不能把其他版本的凭据当作有效批准。
        lookup = self._service.fingerprint(request, task_id=task_id, risk=risk)
        identity = (lookup, self._service.approval_origin(request))
        if identity in self._inflight:
            return ApprovalOutcome(
                approved=False, note="approval already has a waiter", blocked_by="unconfirmed"
            )
        self._inflight.add(identity)
        try:
            return await self._approve(request, owner, risk, lookup)
        finally:
            self._inflight.discard(identity)

    async def _approve(
        self, request: ApprovalRequest, owner: _DriverWaiters | None, risk: RiskLevel, lookup: str
    ) -> ApprovalOutcome:
        task_id = request.task_id
        version = 1
        if task_id is not None and self._tasks is not None:
            task = self._tasks.get(task_id)
            if task is not None:
                version = task.revision
                for step in task.plan.steps:
                    if not step.approval_id:
                        continue
                    bound = self._service.get_approval(step.approval_id)
                    if (
                        bound is not None
                        and bound.lookup_fingerprint == lookup
                        and bound.task_id == task_id
                        and bound.version != version
                        and self._service.approval_origin(bound)
                        == self._service.approval_origin(request)
                    ):
                        # 挂步本身已升版，即使原等待协程先退出也不能另开一张无归属的单。
                        # 只阻断相同操作；不借用旧版批准，也不代替原截止收尾或待核步骤。
                        return ApprovalOutcome(
                            approved=False,
                            blocked_by="unconfirmed",
                            note="prior approval step still attached; check original record",
                        )
        # B5：授权判定指纹绑定 version/过期时间/规则版本；稳定查找键不含过期时间，
        # 仅用于在重放时定位原审批，随后逐项核验绑定，绝不因时间漂移默许放行。
        expires_at = self._service.approval_expiry()
        if request.wait_until is not None:
            expires_at = min(expires_at, request.wait_until)
        loop = asyncio.get_running_loop()
        if expires_at <= self._service.approval_now() or (
            request.wait_deadline is not None and loop.time() >= request.wait_deadline
        ):
            return ApprovalOutcome(approved=False, note="approval timed out", blocked_by="expired")
        rule_version = self._service.rule_version
        digest = self._service.fingerprint(
            request,
            task_id=task_id,
            risk=risk,
            version=version,
            expires_at=expires_at,
            rule_version=rule_version,
        )
        if not request.schedule_trigger_id and await self._service.consume_approval_by_fingerprint(
            digest,
            version=version,
            rule_version=rule_version,
            lookup_fingerprint=lookup,
            request=request,
        ):
            return ApprovalOutcome(approved=True, note="resume reused prior approval")
        if owner is not None:
            owner.check()

        def attach(item: ApprovalRecord) -> None:
            if owner is not None and owner.stopped.done():
                return
            if task_id is not None and self._tasks is not None and item.id not in self._waiting:
                resource = next(
                    (
                        str(value)
                        for key, value in request.arguments.items()
                        if key in ("path", "target", "resource")
                    ),
                    None,
                )
                self._tasks.mark_step_awaiting_approval(task_id, item.id, resource=resource)

        record = await self._service.request_approval(
            request,
            task_id=task_id,
            risk=risk,
            version=version,
            expires_at=expires_at,
            rule_version=rule_version,
            attach=attach,
        )
        # 完全相同的操作可能复用 PENDING。绝不能覆盖原等待者或转移它的取消权。
        if record.id in self._waiting:
            return ApprovalOutcome(
                approved=False, note="approval already has a waiter", blocked_by="unconfirmed"
            )
        # 从创建到注册有效等待者之间不再次让出锁的排队机会。
        remaining = (
            (record.expires_at or expires_at) - self._service.approval_now()
        ).total_seconds()
        deadline = loop.time() + remaining
        if request.wait_deadline is not None:
            deadline = min(deadline, request.wait_deadline)
        if record.id in self._detached:
            deadline = min(deadline, self._detached[record.id].when())
            self._forget_timer(record.id)
        if loop.time() >= deadline:
            expired = await self._service.expire_approval(record.id, wait_elapsed=True)
            if expired is not None:
                self._finish_expiry(expired)
            return ApprovalOutcome(approved=False, note="approval timed out", blocked_by="expired")
        if owner is not None and owner.stopped.done():
            self._watch_detached(record.id, deadline)
            if owner.stopped.result().cause is CancelCause.USER:
                await self.resolve(
                    record.id, approved=False, actor="user", note="cancelled by user"
                )
            owner.check()
        waiter = _ApprovalWaiter(
            loop.create_future(),
            deadline,
            owner,
            scheduled_request=request if record.schedule_trigger_id else None,
        )
        self._waiting[record.id] = waiter
        if owner is not None:
            owner.ids.add(record.id)
        self._pending_event.set()
        try:
            # Register before publishing: a decision can arrive while notification I/O awaits.
            # Keep the await inside finally's scope so cancellation also removes the waiter.
            return await self._wait_for_decision(record, waiter)
        finally:
            if owner is not None:
                owner.ids.discard(record.id)
            self._waiting.pop(record.id, None)
            if not self._waiting:
                self._pending_event.clear()
            if waiter.committed is None and self._service.access_available:
                if record.schedule_trigger_id:
                    await self._service.cancel_detached_prompt(record.id)
                elif not waiter.ready.done():
                    self._watch_detached(record.id, deadline)

    async def resolve(
        self,
        approval_id: str,
        *,
        approved: bool,
        actor: str,
        scope: ApprovalDecisionScope = ApprovalDecisionScope.ONCE,
        note: str | None = None,
        version: int | None = None,
        validate: Callable[[ApprovalRecord], None] | None = None,
    ) -> bool:
        # 锁等待期间原 turn 可能正因停止而退出；这不是“重启后无人等待”。
        original = self._waiting.get(approval_id)

        def live_waiter() -> bool:
            item = self._service.get_approval(approval_id)
            if item and item.schedule_trigger_id:
                return (
                    original is not None
                    and self._waiting.get(approval_id) is original
                    and not original.ready.done()
                    and original.committed is None
                    and self._scheduled_waiter_valid(item, original)
                )
            return original is not None or approval_id in self._waiting

        def wait_elapsed() -> bool:
            now = asyncio.get_running_loop().time()
            current = self._waiting.get(approval_id)
            timer = self._detached.get(approval_id)
            return any(w is not None and now >= w.deadline for w in (original, current)) or (
                timer is not None and now >= timer.when()
            )

        def release(item: ApprovalRecord) -> None:
            if self._tasks is not None and item.task_id is not None:
                self._tasks.release_step_approval(
                    approval_id,
                    task_id=item.task_id,
                    approved=approved,
                    reason=note or "approval rejected",
                )

        def check_task(item: ApprovalRecord) -> None:
            if validate is not None:
                validate(item)
            if not approved or self._tasks is None or not item.task_id or item.schedule_trigger_id:
                return
            task = self._tasks.get(item.task_id)
            if task is None or not task.links.primary_session_id:
                return
            if self._claim_block is not None:
                if self._claim_block(task, item.session_id) is not None:
                    raise _TaskApprovalUnavailable
            elif task.links.proactive_claim_id or task.source.value == "proactive":
                # 未注入组合根验证器的独立 broker 也不能默认放行主动任务。
                raise _TaskApprovalUnavailable
            # 在授权锁内、释放等待步骤之前检查。release 会 touch 任务，之后再判断
            # 可能把旧任务误认作当前任务。最后一轮的原等待者无需再占一次额度。
            if (
                task.links.primary_session_id != item.session_id
                or self._tasks.dispatch_for_session(item.session_id) is not task
                or task.status.value not in ("active", "blocked")
                or (not live_waiter() and (task.round_budget.exhausted or task.dispatch_pending))
            ):
                raise _TaskApprovalUnavailable

        try:
            record, _ = await self._service.decide_pending_approval(
                approval_id,
                approved=approved,
                actor=actor,
                scope=scope,
                note=note,
                version=version,
                validate=check_task,
                live_waiter=live_waiter,
                wait_elapsed=wait_elapsed,
                before_resume=release if self._tasks is not None else None,
            )
        except _TaskApprovalUnavailable:
            return False
        if record is None:
            return False
        if record.status is ApprovalStatus.EXPIRED:
            self._finish_expiry(record)
            return False
        self._forget_timer(approval_id)
        waiter = self._waiting.get(approval_id)
        outcome = ApprovalOutcome(approved=approved, note=note or f"{scope.value} approval")
        if waiter is not None:
            # 仅相信裁决者成功返回的回执。保存失败时内存中的状态未必已落盘。
            waiter.committed = outcome
        # 无人等待的批准已在服务锁内先释放再生成恢复凭据，不能重复释放。
        if not approved or waiter is not None or original is not None:
            try:
                release(record)
            except Exception:
                if (
                    waiter
                    and not waiter.ready.done()
                    and not (waiter.owner and waiter.owner.stopped.done())
                ):
                    waiter.ready.set_result(
                        ApprovalOutcome(
                            approved=False,
                            blocked_by="unconfirmed",
                            note=f"approval {record.status.value}; task step not confirmed, tool not executed",
                        )
                    )
                raise
        if waiter is not None and not waiter.ready.done():
            waiter.ready.set_result(outcome)
        elif (
            not record.schedule_trigger_id
            and waiter is None
            and original is None
            and approved
            and self._on_resume_needed is not None
        ):
            # FIX-03：本进程没有等待中的原 turn（典型的强杀重启场景）。批准已持久化，
            # 由回调驱动自动续跑原任务，无需用户重新发送消息。
            self._on_resume_needed(record)
        # TASK-09：通知可能等待网络或被取消，不得卡住已裁决的工具。
        await self._notify(record, "approved" if approved else "rejected")
        return True

    def product_payload(self, item: ApprovalRecord) -> dict[str, Any]:
        """单记录白名单；仅普通记录保留旧调用号别名，定时单一律用主键。"""
        return {
            "id": item.id,
            "version": item.version,
            "status": item.status.value,
            "approval_id": item.id if item.schedule_trigger_id else item.tool_call_id,
            "tool_call_id": item.tool_call_id,
            "session_id": item.session_id,
            "task_id": item.task_id,
            "source_member": item.source_member,
            "schedule_trigger_id": item.schedule_trigger_id,
            "execution_root": item.execution_root,
            "tool": item.tool,
            "arguments": self._service.redact_arguments(item.arguments),
            "danger": item.danger,
            "risk": item.risk.value,
            "reason": item.reason,
            "must_confirm": item.must_confirm,
            "rememberable": not item.must_confirm,
            "rememberable_known": True,
            "requested_at": item.created_at.isoformat(),
            "timeout_at": item.expires_at.isoformat() if item.expires_at else None,
            "resolved_at": item.resolved_at.isoformat() if item.resolved_at else None,
            "server_now": self._service.approval_now().isoformat(),
        }

    def pending_payloads(self, session_id: str) -> list[dict[str, Any]]:
        return [self.product_payload(item) for item in self.pending(session_id)]

    async def reject_for_session(
        self, session_id: str, call_id: str | None, *, note: str = ""
    ) -> bool:
        """FE 产品接口层兼容：取消会话时在途审批按"拒绝"处理。

        委托统一 resolve(approved=False)，保留 TASK-08 的审计、撤权、步骤释放与
        TASK-09 审批通知语义；不回退到旧 ApprovalBroker 的进程内 future 逻辑。
        """
        for record in self.pending(session_id):
            if call_id is None or record.tool_call_id == call_id or record.id == call_id:
                return await self.resolve(
                    record.id,
                    approved=False,
                    actor="user",
                    note=note or "rejected",
                )
        return False

    async def wait_for_pending(self, *, wait_s: float = 2.0) -> list[ApprovalRecord]:
        await asyncio.wait_for(self._pending_event.wait(), wait_s)
        return self.pending()

    def pending(self, session_id: str | None = None) -> list[ApprovalRecord]:
        return self._service.pending_approvals(session_id)

    def get(self, approval_id: str) -> ApprovalRecord | None:
        return self._service.get_approval(approval_id)

    async def cancel_for_task_settlement(
        self,
        task_id: str,
        reason: str = "task cancelled",
        *,
        actor: str = "user",
        subagent_runs: Any | None = None,
    ) -> dict[str, Any]:
        """B5：完整取消结算（审批/grant/token/resume/子代理），不改旧方法签名。

        FIX-02：原样透传底层的 `ok`/`partial`/`subagents` 失败信息（不吞成成功）；
        审批取消已生效时仍唤醒本地等待者，避免请求悬挂。
        """
        result = await self._service.cancel_for_task(
            task_id, reason, actor=actor, subagent_runs=subagent_runs
        )
        for approval_id in result.get("approvals_cancelled", []):
            self._forget_timer(approval_id)
            waiter = self._waiting.get(approval_id)
            if waiter is not None and not waiter.ready.done():
                waiter.ready.set_result(
                    ApprovalOutcome(
                        approved=False,
                        note=result.get("reason") or "approval cancelled",
                        blocked_by="cancelled",
                    )
                )
        return result

    async def cancel_for_task(self, task_id: str, *, actor: str) -> int:
        """兼容旧调用：仍返回取消的审批数量；新调用方请用 cancel_for_task_settlement。"""
        result = await self.cancel_for_task_settlement(task_id, actor=actor)
        return len(result.get("approvals_cancelled", []))

    def snapshot(self) -> dict[str, Any]:
        return self._service.snapshot()
