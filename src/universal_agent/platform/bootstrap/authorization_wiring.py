"""统一审批接线：把持久化审批凭据接到现有 Approver 与统一任务步骤。

`ToolExecutor` 只认识 `Approver.approve`；这里让它调用 `AuthorizationService`
创建/复用审批记录，等待来自可信用户入口的答复，并把结果同步回任务步骤。
"""

from __future__ import annotations

import asyncio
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


class UnifiedApprovalBroker:
    """进程内等待 + 持久化事实源；重启后新 turn 会重新挂上等待。"""

    def __init__(
        self,
        service: AuthorizationService,
        *,
        tasks: UnifiedTaskService | None = None,
    ) -> None:
        self._service = service
        self._tasks = tasks
        self._waiting: dict[str, asyncio.Future[ApprovalOutcome]] = {}
        self._pending_event = asyncio.Event()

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
        record = await self._service.request_approval(
            request, task_id=task_id, risk=risk, version=version
        )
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
            version=None,
        )
        record = self._service.get_approval(approval_id)
        if record is None or record.status not in (
            ApprovalStatus.APPROVED,
            ApprovalStatus.REJECTED,
        ):
            return False
        if self._tasks is not None and record.task_id is not None:
            self._tasks.release_step_approval(
                approval_id, approved=approved, reason=note or "approval rejected"
            )
        future = self._waiting.get(approval_id)
        if future is not None and not future.done():
            future.set_result(
                ApprovalOutcome(approved=approved, note=note or f"{scope.value} approval")
            )
        return True

    async def wait_for_pending(self, *, wait_s: float = 2.0) -> list[ApprovalRecord]:
        await asyncio.wait_for(self._pending_event.wait(), wait_s)
        return self.pending()

    def pending(self, session_id: str | None = None) -> list[ApprovalRecord]:
        return self._service.pending_approvals(session_id)

    def get(self, approval_id: str) -> ApprovalRecord | None:
        return self._service.get_approval(approval_id)

    async def cancel_for_task(self, task_id: str, *, actor: str) -> int:
        count = await self._service.cancel_approvals_for_task(task_id, actor=actor)
        for approval in self._service.cancelled_approvals_for_task(task_id):
            future = self._waiting.get(approval.id)
            if future is not None and not future.done():
                future.set_result(ApprovalOutcome(approved=False, note="approval cancelled"))
        return count

    def snapshot(self) -> dict[str, Any]:
        return self._service.snapshot()
