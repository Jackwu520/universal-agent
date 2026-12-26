"""统一授权 Policy 适配器：把 AuthorizationService 接到现有 ToolExecutor。

`ToolExecutor` 只认识 `Policy.check / check_async / peek`，所以这里把服务判定
转成既有 `Decision`，并通过扩展字段携带风险、授权依据与审批 ID。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from universal_agent.security.contracts import AuthorizationDecision
from universal_agent.security.permission import (
    DangerLevel,
    Decision,
    PermissionMode,
    Policy,
)
from universal_agent.security.service import AuthorizationService


def to_decision(result: AuthorizationDecision, *, task_id: str | None = None) -> Decision:
    """把授权服务判定逐字段映射为执行器认识的 `Decision`（唯一实现）。"""
    return Decision(
        kind=result.kind,
        reason=result.reason,
        rule=result.rule,
        remember=result.remember,
        risk=result.risk.value,
        grant_id=result.grant_id,
        approval_id=result.approval_id,
        task_id=task_id,
        must_confirm=result.must_confirm,
    )


# 兼容别名：保持原有模块私有名可被引用，行为与 `to_decision` 完全一致。
_to_decision = to_decision


class UnifiedAuthorizationPolicy(Policy):
    """每次 turn 构造一个，绑定当前会话/任务/主体，避免全局上下文串台。"""

    def __init__(
        self,
        service: AuthorizationService,
        *,
        session_id: str,
        base: Policy | None = None,
        task_id: str | None = None,
        subject: str | None = None,
    ) -> None:
        super().__init__(
            mode=base.mode if base is not None else PermissionMode.ASK,
            rules=base.rules if base is not None else (),
        )
        self._service = service
        self._session_id = session_id
        self._task_id = task_id
        self._subject = subject
        self._base_mode = base.mode if base is not None else PermissionMode.ASK

    def task_execution_block_reason(self, task_id: str | None, session_id: str) -> str | None:
        """执行前按显式 task_id 查终态；未绑定任务时返回 None。"""
        return self._service.task_terminal_reason(task_id, session_id=session_id)

    async def check_async(
        self, tool: str, arguments: dict[str, Any], danger: DangerLevel
    ) -> Decision:
        return to_decision(
            await self._service.decide(
                tool,
                arguments,
                danger,
                session_id=self._session_id,
                task_id=self._task_id,
                subject=self._subject,
                mode=self._base_mode,
            ),
            task_id=self._task_id,
        )

    def peek(self, tool: str, arguments: dict[str, Any], danger: DangerLevel) -> Decision:
        return to_decision(
            self._service.peek_decide(
                tool,
                arguments,
                danger,
                session_id=self._session_id,
                task_id=self._task_id,
                subject=self._subject,
                mode=self._base_mode,
            ),
            task_id=self._task_id,
        )

    def check(self, tool: str, arguments: Mapping[str, Any], danger: DangerLevel) -> Decision:
        return self.peek(tool, dict(arguments), danger)
