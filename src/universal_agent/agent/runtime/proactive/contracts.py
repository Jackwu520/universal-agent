"""Proactive Engine 数据契约：决策记录、优先级、模型候选输出与预算配置。

设计约束（对应 TASK-05 §5.1 / §5.9 / §5.10）：

- **决策只有四种**：`IGNORE` / `NOTIFY` / `ASK` / `EXECUTE`。`EXECUTE` 只表示
  "提出执行已获授权任务的候选意图"，本阶段没有任何执行副作用（不创建 Goal、
  不调用工具、不操作设备）。
- **权威字段由程序生成**：`decision_id`、`trigger_id`、`scope`、`authorization_ref`、
  `evidence_refs`、`created_at`、`expires_at`、`requires_approval` 等都由引擎写入并
  校验；模型只能给出受限候选字段（决策、优先级、理由、建议、候选动作、只读查询请求）。
- **模型输出严格解析**：任何多余字段（例如试图伪造 `authorization_ref` / `scope` /
  `requires_approval`）、超出枚举的值、非法 JSON 都判为非法输出，由引擎保守处理。
- **优先级分四级**：P0 紧急 / P1 重要 / P2 普通 / P3 建议。模型只能给出 P2/P3；
  引擎会把模型输出的 P0/P1 降级为 P2，防止模型自行把普通事项升级为紧急来绕过
  免打扰与频率限制。
"""

from __future__ import annotations

import math
from datetime import datetime, time
from enum import StrEnum
from typing import Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator

from universal_agent.agent.intelligence.contracts.types import JsonValue, StrictModel
from universal_agent.platform.infrastructure.scheduler.contracts import to_utc


class DecisionKind(StrEnum):
    """四种决策语义（见 TASK-05 §5.1）。"""

    IGNORE = "IGNORE"
    NOTIFY = "NOTIFY"
    ASK = "ASK"
    EXECUTE = "EXECUTE"


class Priority(StrEnum):
    """优先级：P0 紧急 / P1 重要 / P2 普通 / P3 建议。"""

    P0 = "P0"
    P1 = "P1"
    P2 = "P2"
    P3 = "P3"


_PRIORITY_ALIASES: dict[str, Priority] = {
    "p0": Priority.P0,
    "urgent": Priority.P0,
    "critical": Priority.P0,
    "emergency": Priority.P0,
    "p1": Priority.P1,
    "high": Priority.P1,
    "important": Priority.P1,
    "p2": Priority.P2,
    "normal": Priority.P2,
    "medium": Priority.P2,
    "p3": Priority.P3,
    "suggestion": Priority.P3,
    "low": Priority.P3,
}


def parse_priority(raw: object) -> Priority | None:
    """把配置/模型给出的优先级字样规范化为 `Priority`；无法识别返回 None。"""
    if isinstance(raw, Priority):
        return raw
    if not isinstance(raw, str):
        return None
    return _PRIORITY_ALIASES.get(raw.strip().lower())


class DecisionSource(StrEnum):
    """决策来源：确定性规则路径（零模型）或模型认知路径。"""

    RULE = "rule"
    MODEL = "model"


class DecisionStatus(StrEnum):
    """持久化决策状态：`ACTIVE` 可用；`STALE` 已失效（授权撤销/规则变化/过期）。"""

    ACTIVE = "active"
    STALE = "stale"


class DecisionClaimStatus(StrEnum):
    """决策→执行任务的认领状态；两个中断点都可对被对账，不等于执行许可。

    `TASK_CREATED` / `SESSION_CREATED` 是崩溃/中断的可恢复检查点；只有 `BOUND`
    才表示会话绑定已提交。`BLOCKED` 表示决策非 EXECUTE 或已失效，仅作标记，
    不删除任何任务或用户数据。
    """

    TASK_CREATED = "task_created"
    SESSION_CREATED = "session_created"
    BOUND = "bound"
    BLOCKED = "blocked"


class DecisionClaim(StrictModel):
    """一次触发到唯一执行任务的认领关系（先持久化，再创建会话）。

    `trigger_id` 是幂等键：同一次触发只能认领一个任务；`decision_id` 与
    `required_version` 把认领关系钉在当时的权威决策/规则版本上，后续对账可
    发现"任务已建但决策非 EXECUTE / 决策已失效"的历史误映射。
    """

    claim_id: str = Field(min_length=1, max_length=200)
    decision_id: str = Field(min_length=1, max_length=64)
    trigger_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=64)
    task_key: str = Field(min_length=1, max_length=256)
    required_version: str | None = Field(default=None, max_length=64)
    status: DecisionClaimStatus = DecisionClaimStatus.TASK_CREATED
    block_reason: str | None = Field(default=None, max_length=256)
    session_id: str | None = Field(default=None, max_length=128)
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at", mode="after")
    @classmethod
    def _claim_aware(cls, value: datetime) -> datetime:
        return to_utc(value)


class QueryKind(StrEnum):
    """受限只读查询白名单（TASK-05 §5.5）。"""

    MEMORY = "memory"
    EXPERIENCE = "experience"
    GOAL = "goal"
    TASK = "task"
    WORLD = "world"


class FeedbackOutcome(StrEnum):
    """用户对一条决策反馈的三种结果。"""

    ACCEPTED = "accepted"
    REJECTED = "rejected"
    RESOLVED = "resolved"


class ModelTrace(StrictModel):
    """一次决策中模型调用的真实用量记录（TASK-05 §5.7 / §5.9）。"""

    provider: str = ""
    model: str = ""
    local: bool = False
    requests: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    failures: tuple[str, ...] = ()
    blocked_queries: tuple[str, ...] = ()
    fallback_blocked: bool = False


class DecisionRecord(StrictModel):
    """一条可追溯、可恢复的结构化主动决策记录（TASK-05 §5.9 / §5.10）。

    `trigger_id` 是逻辑唯一键：同一触发重复消费不得产生第二条决策记录。持久化由
    `ProactiveStore` 保证（提交决策与触发状态确认是两步；崩溃后重放同一触发只返回
    已存在的决策，不重复调模型、不重复生效）。
    """

    decision_id: str = Field(min_length=1, max_length=64)
    trigger_id: str = Field(min_length=1, max_length=128)
    trigger_origin: str = Field(default="schedule", max_length=32)
    decision: DecisionKind
    priority: Priority = Priority.P2
    reason: str = Field(min_length=1, max_length=2000)
    evidence_refs: tuple[str, ...] = ()
    suggestion: str | None = Field(default=None, max_length=2000)
    proposed_action: dict[str, JsonValue] | None = None
    scope: str = Field(default="local", min_length=1, max_length=64)
    authorization_ref: str | None = Field(default=None, max_length=128)
    requires_approval: bool = False
    created_at: datetime
    expires_at: datetime | None = None
    decision_source: DecisionSource
    status: DecisionStatus = DecisionStatus.ACTIVE
    suppressed_by: str | None = Field(default=None, max_length=64)
    category: str | None = Field(default=None, max_length=128)
    cooldown_key: str | None = Field(default=None, max_length=256)
    model_trace: ModelTrace | None = None
    policy_notes: tuple[str, ...] = ()
    stale_reason: str | None = Field(default=None, max_length=256)
    stale_at: datetime | None = None

    @field_validator("created_at", "expires_at", "stale_at", mode="after")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        return None if value is None else to_utc(value)

    @property
    def is_effective_suggestion(self) -> bool:
        """是否是生效的主动建议/候选执行意图（排除 IGNORE 与被注意力控制抑制的记录）。"""
        return self.decision is not DecisionKind.IGNORE and self.suppressed_by is None


class ModelDecisionDraft(StrictModel):
    """模型候选输出（受限字段）。权威字段一律不在其中，多余字段会被 `extra=forbid` 拒绝。"""

    decision: DecisionKind | None = None
    priority: str | None = Field(default=None, max_length=32)
    reason: str = Field(default="", max_length=2000)
    suggestion: str | None = Field(default=None, max_length=2000)
    proposed_action: dict[str, JsonValue] | None = None
    queries: list[dict[str, JsonValue]] = Field(default_factory=list, max_length=4)


MODEL_DECISION_KEYS: frozenset[str] = frozenset(
    {"decision", "priority", "reason", "suggestion", "proposed_action", "queries"}
)


class BudgetUsage(StrictModel):
    """单个触发在跨调用/跨重启下累计的资源用量（TASK-05 §5.6）。"""

    trigger_id: str = Field(min_length=1, max_length=128)
    model_requests: int = Field(default=0, ge=0)
    read_queries: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    failures: tuple[str, ...] = ()

    def can_call_model(self, config: ProactiveConfig) -> bool:
        return self.model_requests < config.max_model_requests

    def can_query(self, config: ProactiveConfig) -> bool:
        return self.read_queries < config.max_read_queries

    def remaining_input_tokens(self, config: ProactiveConfig) -> int:
        return max(0, config.input_token_budget - self.input_tokens)


class QueryOutcome(StrictModel):
    """一次白名单只读查询的执行结果；结果文本永远作为不可信数据喂给模型。"""

    index: int = Field(ge=0)
    kind: str
    ok: bool
    data: JsonValue | None = None
    error: str | None = None
    evidence_ref: str = Field(min_length=1)


def _parse_hhmm(raw: str, *, field_name: str) -> time:
    text = raw.strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise ValueError(f"{field_name} must be HH:MM, got {raw!r}")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError as exc:
        raise ValueError(f"{field_name} must be HH:MM, got {raw!r}") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"{field_name} out of range: {raw!r}")
    return time(hour=hour, minute=minute)


class ProactiveConfig(StrictModel):
    """主动认知引擎的运行配置（全部可由 Settings 调整，带保守默认值）。"""

    # 单次认知（一个触发）资源预算
    max_model_requests: int = Field(default=2, ge=1, le=16)
    max_read_queries: int = Field(default=2, ge=0, le=16)
    total_timeout_s: float = Field(default=30.0, gt=0, le=600)
    input_token_budget: int = Field(default=4096, ge=64)
    max_output_tokens: int = Field(default=512, ge=16, le=16384)
    # 注意力与打扰控制
    daily_suggestion_limit: int = Field(default=3, ge=0)
    cooldown_seconds: float = Field(default=86400.0, ge=0, le=31_536_000)
    rejection_cooldown_seconds: float = Field(default=604800.0, ge=0, le=31_536_000)
    resolved_retention_seconds: float = Field(default=604800.0, ge=0, le=31_536_000)
    dnd_start: str | None = None
    dnd_end: str | None = None
    timezone: str = "UTC"
    # 决策有效期与触发新鲜度
    decision_ttl_seconds: float = Field(default=3600.0, gt=0, le=31_536_000)
    trigger_max_age_seconds: float = Field(default=300.0, gt=0, le=31_536_000)
    # 删除总量有界
    max_decisions: int = Field(default=500, ge=1, le=100_000)
    max_budget_entries: int = Field(default=200, ge=1, le=10_000)

    @field_validator(
        "total_timeout_s",
        "cooldown_seconds",
        "rejection_cooldown_seconds",
        "resolved_retention_seconds",
        "decision_ttl_seconds",
        "trigger_max_age_seconds",
    )
    @classmethod
    def _finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("config numbers must be finite")
        return value

    @model_validator(mode="after")
    def _validate_shape(self) -> Self:
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone: {self.timezone!r}") from exc
        if (self.dnd_start is None) != (self.dnd_end is None):
            raise ValueError("dnd_start and dnd_end must be configured together")
        if self.dnd_start is not None and self.dnd_end is not None:
            _parse_hhmm(self.dnd_start, field_name="dnd_start")
            _parse_hhmm(self.dnd_end, field_name="dnd_end")
        return self

    @property
    def dnd_enabled(self) -> bool:
        return self.dnd_start is not None and self.dnd_end is not None

    def local_datetime(self, now: datetime) -> datetime:
        return to_utc(now).astimezone(ZoneInfo(self.timezone))

    def in_dnd(self, now: datetime) -> bool:
        """当前本地时间是否位于免打扰窗口（支持跨午夜，例如 22:00–07:00）。"""
        if self.dnd_start is None or self.dnd_end is None:
            return False
        start = _parse_hhmm(self.dnd_start, field_name="dnd_start")
        end = _parse_hhmm(self.dnd_end, field_name="dnd_end")
        if start == end:
            return False
        local = self.local_datetime(now).time()
        if start < end:
            return start <= local < end
        return local >= start or local < end

    def local_day_key(self, now: datetime) -> str:
        """每日建议额度按配置时区的自然日计数。"""
        return self.local_datetime(now).date().isoformat()


def new_decision_id() -> str:
    """生成决策记录标识。"""
    import uuid

    return f"dec_{uuid.uuid4().hex[:16]}"


__all__ = [
    "MODEL_DECISION_KEYS",
    "BudgetUsage",
    "DecisionClaim",
    "DecisionClaimStatus",
    "DecisionKind",
    "DecisionRecord",
    "DecisionSource",
    "DecisionStatus",
    "FeedbackOutcome",
    "ModelDecisionDraft",
    "ModelTrace",
    "Priority",
    "ProactiveConfig",
    "QueryKind",
    "QueryOutcome",
    "new_decision_id",
    "parse_priority",
]
