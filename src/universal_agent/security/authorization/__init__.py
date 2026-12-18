"""统一授权：风险分级、授权生命周期、持久化审批、撤权与审计。"""

from universal_agent.security.authorization.contracts import (
    ApprovalDecisionScope,
    ApprovalRecord,
    ApprovalStatus,
    AuditKind,
    AuthorizationDecision,
    AuthorizationGrant,
    GrantScope,
    GrantStatus,
    RiskLevel,
)
from universal_agent.security.authorization.service import AuthorizationService

__all__ = [
    "ApprovalDecisionScope",
    "ApprovalRecord",
    "ApprovalStatus",
    "AuditKind",
    "AuthorizationDecision",
    "AuthorizationGrant",
    "AuthorizationService",
    "GrantScope",
    "GrantStatus",
    "RiskLevel",
]
