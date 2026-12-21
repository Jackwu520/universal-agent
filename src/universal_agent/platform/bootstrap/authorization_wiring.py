"""统一审批接线：把持久化审批凭据接到现有 Approver 与统一任务步骤。

`ToolExecutor` 只认识 `Approver.approve`；这里让它调用 `AuthorizationService`
创建/复用审批记录，等待来自可信用户入口的答复，并把结果同步回任务步骤。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import timedelta
from typing import Any

from universal_agent.agent.runtime.task.service import UnifiedTaskService
from universal_agent.security.authorization.contracts import (
    ApprovalDecisionScope,
    ApprovalRecord,
    ApprovalStatus,
    RiskLevel,
)
from universal_agent.security.authorization.service import AuthorizationService
from universal_agent.security.policy.permission import (
    ApprovalOutcome,
    ApprovalRequest,
)

_LOGGER = logging.getLogger(__name__)


class UnifiedApprovalBroker:
    """进程内等待 + 持久化事实源；重启后新 turn 会重新挂上等待。"""

    def __init__(
        self,
        service: AuthorizationService,
        *,
        tasks: UnifiedTaskService | None = None,
        on_resume_needed: Any = None,
        on_approval_event: Any = None,
    ) -> None:
        self._service = service
        self._tasks = tasks
        self._waiting: dict[str, asyncio.Future[ApprovalOutcome]] = {}
        self._pending_event = asyncio.Event()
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

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        risk = (
            RiskLevel(request.risk)
            if request.risk in {item.value for item in RiskLevel}
            else self._service.classify(request.tool, request.danger, request.arguments)
        )
        task_id = request.task_id
        version = 1
        if task_id is not None and self._tasks is not None:
            task = self._tasks.get(task_id)
            if task is not None:
                version = task.revision
        # B5：授权判定指纹绑定 version/过期时间/规则版本；稳定查找键不含过期时间，
        # 仅用于在重放时定位原审批，随后逐项核验绑定，绝不因时间漂移默许放行。
        expires_at = self._service.approval_expiry()
        rule_version = self._service.rule_version
        lookup = self._service.fingerprint(request, task_id=task_id, risk=risk)
        digest = self._service.fingerprint(
            request,
            task_id=task_id,
            risk=risk,
            version=version,
            expires_at=expires_at,
            rule_version=rule_version,
        )
        if await self._service.consume_approval_by_fingerprint(
            digest,
            version=version,
            rule_version=rule_version,
            lookup_fingerprint=lookup,
        ):
            return ApprovalOutcome(approved=True, note="resume reused prior approval")
        record = await self._service.request_approval(
            request,
            task_id=task_id,
            risk=risk,
            version=version,
            expires_at=expires_at,
            rule_version=rule_version,
        )
        # TASK-09：审批请求 → 持久化通知（P1，待审批走可信入口）。
        await self._notify(record, "requested")
        if task_id is not None and self._tasks is not None:
            resource = next(
                (
                    str(value)
                    for key, value in request.arguments.items()
                    if key in ("path", "target", "resource")
                ),
                None,
            )
            self._tasks.mark_step_awaiting_approval(task_id, record.id, resource=resource)
        loop = asyncio.get_running_loop()
        future: asyncio.Future[ApprovalOutcome] = loop.create_future()
        self._waiting[record.id] = future
        self._pending_event.set()
        try:
            return await future
        finally:
            self._waiting.pop(record.id, None)
            if not self._waiting:
                self._pending_event.clear()

    async def resolve(
        self,
        approval_id: str,
        *,
        approved: bool,
        actor: str,
        scope: ApprovalDecisionScope = ApprovalDecisionScope.ONCE,
        note: str | None = None,
        version: int | None = None,
    ) -> bool:
        existing = self._service.get_approval(approval_id)
        if existing is None or existing.status is not ApprovalStatus.PENDING:
            return False
        await self._service.resolve_approval(
            approval_id,
            approved=approved,
            actor=actor,
            scope=scope,
            note=note,
            version=version,
        )
        record = self._service.get_approval(approval_id)
        if record is None or record.status not in (
            ApprovalStatus.APPROVED,
            ApprovalStatus.REJECTED,
        ):
            return False
        # TASK-09：审批状态变化 → 持久化通知。
        await self._notify(record, "approved" if approved else "rejected")
        if self._tasks is not None and record.task_id is not None:
            self._tasks.release_step_approval(
                approval_id, approved=approved, reason=note or "approval rejected"
            )
        future = self._waiting.get(approval_id)
        if future is not None and not future.done():
            future.set_result(
                ApprovalOutcome(approved=approved, note=note or f"{scope.value} approval")
            )
        elif approved and self._on_resume_needed is not None:
            # FIX-03：本进程没有等待中的原 turn（典型的强杀重启场景）。批准已持久化，
            # 由回调驱动自动续跑原任务，无需用户重新发送消息。
            self._on_resume_needed(record)
        return True

    def pending_payloads(self, session_id: str) -> list[dict[str, Any]]:
        """FE 产品接口层兼容：审批条目的完整产品元信息（参数脱敏）。

        事实源仍是统一审批服务；不引入第二套审批存储，也不反向依赖 interfaces 层。
        """
        redact_arguments = self._service.redact_arguments
        result: list[dict[str, Any]] = []
        for item in self.pending(session_id):
            must_confirm = bool(getattr(item, "must_confirm", False))
            result.append(
                {
                    "approval_id": item.tool_call_id,
                    "session_id": item.session_id,
                    "tool_call_id": item.tool_call_id,
                    "tool": item.tool,
                    "arguments": redact_arguments(item.arguments or {}),
                    "danger": str(item.danger),
                    "reason": item.reason,
                    "must_confirm": must_confirm,
                    "rememberable": not must_confirm,
                    "rememberable_known": True,
                    "requested_at": item.created_at.isoformat() if item.created_at else None,
                    "timeout_at": (
                        item.expires_at.isoformat()
                        if item.expires_at
                        else (
                            (item.created_at + timedelta(seconds=3600)).isoformat()
                            if item.created_at
                            else None
                        )
                    ),
                }
            )
        return result

    def all_pending_payloads(self) -> list[dict[str, Any]]:
        sessions = {record.session_id for record in self.pending()}
        result: list[dict[str, Any]] = []
        for session_id in sorted(sessions):
            result.extend(self.pending_payloads(session_id))
        return result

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
        """B5：完整取消结算（审批/grant/token/resume/子代理），不改旧方法签名。"""
        result = await self._service.cancel_for_task(
            task_id, reason, actor=actor, subagent_runs=subagent_runs
        )
        for approval_id in result.get("approvals_cancelled", []):
            future = self._waiting.get(approval_id)
            if future is not None and not future.done():
                future.set_result(
                    ApprovalOutcome(approved=False, note=result.get("reason") or "approval cancelled")
                )
        return result

    async def cancel_for_task(self, task_id: str, *, actor: str) -> int:
        """兼容旧调用：仍返回取消的审批数量；新调用方请用 cancel_for_task_settlement。"""
        result = await self.cancel_for_task_settlement(task_id, actor=actor)
        return len(result.get("approvals_cancelled", []))

    def snapshot(self) -> dict[str, Any]:
        return self._service.snapshot()
