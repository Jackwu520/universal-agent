"""Proactive Engine：轻量级主动认知决策（TASK-05）。

一条有效触发（时间 / 事件）进入这里后，只在预算与授权内做**决策**并持久化：

    contracts.py  决策契约、优先级、模型候选输出、预算与配置
    store.py      决策记录 + 注意力/预算状态的原子持久化（按 trigger_id 幂等）
    queries.py    受限只读补充查询（白名单校验 + 无副作用执行）
    model.py      共享主模型 / 独立认知模型的受限客户端与严格输出解析
    service.py    ProactiveEngine：资格检查 → 规则/模型决策 → 注意力 → 落盘

本模块不执行任何外部副作用（不建 Goal、不调工具、不操作设备、不通知投递）。
"""

from __future__ import annotations

from universal_agent.agent.runtime.proactive.contracts import (
    MODEL_DECISION_KEYS,
    BudgetUsage,
    DecisionKind,
    DecisionRecord,
    DecisionSource,
    DecisionStatus,
    FeedbackOutcome,
    ModelDecisionDraft,
    ModelTrace,
    Priority,
    ProactiveConfig,
    QueryKind,
    QueryOutcome,
    new_decision_id,
    parse_priority,
)
from universal_agent.agent.runtime.proactive.model import (
    ModelCallResult,
    ProactiveModelClient,
    estimate_messages_tokens,
    infer_local_provider,
    parse_model_output,
)
from universal_agent.agent.runtime.proactive.queries import (
    ALLOWED_QUERY_HELP,
    ProactiveQueryProviders,
    QueryRejectionError,
    ReadOnlyQueryExecutor,
    ValidatedQuery,
    validate_query,
)
from universal_agent.agent.runtime.proactive.service import ProactiveEngine
from universal_agent.agent.runtime.proactive.store import (
    ProactiveAttentionState,
    ProactiveStateError,
    ProactiveStore,
)

__all__ = [
    "ALLOWED_QUERY_HELP",
    "MODEL_DECISION_KEYS",
    "BudgetUsage",
    "DecisionKind",
    "DecisionRecord",
    "DecisionSource",
    "DecisionStatus",
    "FeedbackOutcome",
    "ModelCallResult",
    "ModelDecisionDraft",
    "ModelTrace",
    "Priority",
    "ProactiveAttentionState",
    "ProactiveConfig",
    "ProactiveEngine",
    "ProactiveModelClient",
    "ProactiveQueryProviders",
    "ProactiveStateError",
    "ProactiveStore",
    "QueryKind",
    "QueryOutcome",
    "QueryRejectionError",
    "ReadOnlyQueryExecutor",
    "ValidatedQuery",
    "estimate_messages_tokens",
    "infer_local_provider",
    "new_decision_id",
    "parse_model_output",
    "parse_priority",
    "validate_query",
]
