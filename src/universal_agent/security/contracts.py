"""统一授权的数据契约：风险等级、授权、审批与审计事件。

这里只定义"是什么"，不定义"谁来决定"。判定与持久化在 `service.py`，
执行接入在 `bootstrap`。契约放在 security 分区内，避免 runtime
或 interfaces 反向定义安全语义。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import AwareDatetime, Field

from universal_agent.model.types import StrictModel
from universal_agent.security.permission import (
    DecisionKind,
    PermissionMode,
)


class OwnerDevice(StrictModel):
    """一个配对设备对应一个可撤销会话。凭据摘要仅写授权文件，不进 API 投影。"""

    id: str = Field(pattern=r"^dev_[a-f0-9]{32}$")
    name: str = Field(min_length=1, max_length=60)
    issued_at: AwareDatetime
    expires_at: AwareDatetime
    revoked_at: AwareDatetime | None
    credential_digest: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)

    def public(self) -> dict[str, str | None]:
        return self.model_dump(mode="json", exclude={"credential_digest"})


class AttachmentBinding(StrictModel):
    """只认服务端实际落盘的原件、类型和旁路，不能用短 ID 或客户端路径授权。"""

    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    suffixes: tuple[str, ...]
    text_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class OwnerAccess(StrictModel):
    version: Literal[1]
    owner_id: str = Field(pattern=r"^owner_[a-f0-9]{32}$")
    devices: dict[str, OwnerDevice]
    # session_id -> 规范附件目录 -> attachment_id -> 原件。空映射是新会话，缺键不是。
    sessions: dict[str, dict[str, dict[str, AttachmentBinding]]] = Field(default_factory=dict)
    standalone_tasks: tuple[str, ...] = ()
    deleting_sessions: tuple[str, ...] = ()


class RiskLevel(StrEnum):
    """风险等级：R0 最低，R4 最高；未知一律按 R3 处理。"""

    R0 = "R0"
    R1 = "R1"
    R2 = "R2"
    R3 = "R3"
    R4 = "R4"


RISK_RANK: dict[RiskLevel, int] = {
    RiskLevel.R0: 0,
    RiskLevel.R1: 1,
    RiskLevel.R2: 2,
    RiskLevel.R3: 3,
    RiskLevel.R4: 4,
}

# 统一任务的终态取值（与 agent.kernel.types.task.UnifiedTaskStatus 对齐）。
# 终态任务仍须能按显式 task_id 命中：current_for_session 只返回活动任务，
# 执行前守卫靠这张表识别 CANCELLED/ARCHIVED，防止排队中的旧调用误执行。
TASK_TERMINAL_STATUSES = frozenset({"cancelled", "archived"})


class GrantScope(StrEnum):
    ONCE = "once"
    TASK = "task"
    TIMED = "timed"
    LIMITED = "limited"
    LONG_TERM = "long_term"


class GrantStatus(StrEnum):
    ACTIVE = "active"
    DISABLED = "disabled"
    REVOKED = "revoked"
    EXPIRED = "expired"
    EXHAUSTED = "exhausted"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    CONSUMED = "consumed"


class ApprovalDecisionScope(StrEnum):
    ONCE = "once"
    TASK = "task"
    TIMED = "timed"


class AuditKind(StrEnum):
    GRANT_CREATED = "grant_created"
    GRANT_UPDATED = "grant_updated"
    GRANT_DISABLED = "grant_disabled"
    GRANT_REVOKED = "grant_revoked"
    APPROVAL_REQUESTED = "approval_requested"
    APPROVAL_APPROVED = "approval_approved"
    APPROVAL_REJECTED = "approval_rejected"
    APPROVAL_CANCELLED = "approval_cancelled"
    APPROVAL_EXPIRED = "approval_expired"
    TOOL_DECIDED = "tool_decided"
    TOOL_EXECUTED = "tool_executed"
    EMERGENCY_STOP = "emergency_stop"
    EMERGENCY_RESUME = "emergency_resume"
    PLUGIN_CLAIM = "plugin_claim"
    RECOVERED = "recovered"
    # FIX-03：审批恢复执行的审计事件
    RESUME_SCHEDULED = "resume_scheduled"
    RESUME_EXECUTED = "resume_executed"
    RESUME_BLOCKED = "resume_blocked"
    # F05：任务进入终态（CANCELLED/ARCHIVED），执行前守卫据此拒绝旧调用
    TASK_TERMINAL = "task_terminal"
    # R06：最终准入消费额度时写盘失败，fail-closed 留审计
    GRANT_CONSUME_FAILED = "grant_consume_failed"


class AuthorizationGrant(StrictModel):
    id: str = Field(min_length=1, max_length=120)
    name: str = Field(default="", max_length=200)
    scope: GrantScope
    status: GrantStatus = GrantStatus.ACTIVE
    mode: PermissionMode = PermissionMode.ASK
    #  glob 匹配工具名、路径/资源参数与动作；空元组表示不限制该维度。
    tools: tuple[str, ...] = ()
    resources: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()
    # 允许自动放行的最高风险；长期授权不得覆盖 R4。
    max_risk: RiskLevel = RiskLevel.R2
    session_id: str | None = None
    task_id: str | None = None
    subject: str | None = None  # user / schedule / subagent:<id> 等执行主体标签
    expires_at: datetime | None = None
    max_uses: int | None = Field(default=None, ge=1)
    used: int = 0
    actor: str = "user"
    reason: str = ""
    created_at: datetime
    updated_at: datetime


class ApprovalRecord(StrictModel):
    id: str = Field(min_length=1, max_length=120)
    fingerprint: str = Field(min_length=1, max_length=200)
    # B5：不含过期时间的稳定查找键（仅用于重放定位，不承载授权判定）。
    lookup_fingerprint: str | None = None
    session_id: str
    tool_call_id: str | None = None
    task_id: str | None = None
    tool: str
    arguments: dict[str, object] = Field(default_factory=dict)
    danger: str
    risk: RiskLevel
    reason: str
    must_confirm: bool = False
    status: ApprovalStatus = ApprovalStatus.PENDING
    decision_scope: ApprovalDecisionScope = ApprovalDecisionScope.ONCE
    grant_id: str | None = None
    note: str | None = None
    created_at: datetime
    expires_at: datetime | None = None
    resolved_at: datetime | None = None
    version: int = 1
    # B5：规则版本。审批指纹据此绑定策略版本；旧记录缺省为 None，保持可读。
    rule_version: str | None = None
    # 旧记录无快照时保持未知，不能借用今天的会话目录或成员。
    execution_root: str | None = None
    source_member: str | None = None
    source_session_id: str | None = None
    # 原触发唯一、原等待者唯一。不能据此签发前台自动续跑凭据。
    schedule_trigger_id: str | None = Field(default=None, min_length=1)


class ApprovalToken(StrictModel):
    id: str
    approval_id: str
    fingerprint: str
    lookup_fingerprint: str | None = None
    created_at: datetime
    consumed: bool = False
    # B5：取消/撤权时标记作废；旧记录缺省为 False，保持可读。
    revoked: bool = False


class ResumeStatus(StrEnum):
    """审批恢复执行的状态。"""

    PENDING = "pending"  # 已批准、待重新驱动原操作
    EXECUTED = "executed"  # 已重新驱动并完成核验
    BLOCKED = "blocked"  # 重新校验未通过，禁止执行
    INVALIDATED = "invalidated"  # 参数/授权变化，旧意图作废


class ResumeIntent(StrictModel):
    """FIX-03：审批通过后恢复执行所需的最小操作信息。

    审批等待发生在工具 handler 之前（ToolExecutor._ask 在 _execute 之前），
    因此"等待审批"时操作**尚未执行**，可以安全重放。本记录只保存重放所需的
    最小信息，不复制会话历史、不复制完整任务成果。
    """

    id: str
    approval_id: str
    fingerprint: str
    session_id: str
    task_id: str | None = None
    tool_call_id: str | None = None
    tool: str
    arguments: dict[str, object] = Field(default_factory=dict)
    danger: str
    risk: RiskLevel
    version: int = 1
    # B5：恢复意图绑定原审批的 version / 过期时间 / 规则版本。缺省 None 兼容旧记录，
    # 但校验路径要求新增绑定齐全，缺失即拒绝恢复（不默许）。
    approval_expires_at: datetime | None = None
    rule_version: str | None = None
    status: ResumeStatus = ResumeStatus.PENDING
    reason: str = ""
    created_at: datetime
    resolved_at: datetime | None = None


class AuditEvent(StrictModel):
    id: str
    at: datetime
    kind: AuditKind
    actor: str
    session_id: str | None = None
    task_id: str | None = None
    tool: str | None = None
    resource: str | None = None
    grant_id: str | None = None
    approval_id: str | None = None
    decision: str | None = None
    risk: RiskLevel | None = None
    reason: str = ""
    detail: dict[str, object] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AuthorizationDecision:
    kind: DecisionKind
    reason: str
    rule: str | None = None
    remember: bool = True
    risk: RiskLevel = RiskLevel.R3
    grant_id: str | None = None
    approval_id: str | None = None
    must_confirm: bool = False
