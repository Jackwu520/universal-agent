"""外部事件契约、Trigger 规则模型与确定性条件求值。

本模块只放**数据契约与纯函数**，不碰磁盘也不碰事件循环：

- `ExternalEvent`：统一外部事件契约。严格校验（未知字段拒绝、时间统一成 UTC、
  载荷大小/深度/键数有界、只接受 JSON 标量/容器）。事件**没有**权限/身份字段：
  `source` 只是"哪个适配器报上来的"声明，字符串本身不是凭证、不构成授权；
  payload 是原始环境事实（不可信内容），永远不会被当作授权声明解释。
- `TriggerRule`：确定性触发规则。条件是一棵受限的条件树（相等/不等/数值大小/
  存在性/与或非），由 `evaluate_condition` 用确定性程序逻辑求值——**不调用模型、
  不执行任意 Python/Shell/用户动态代码**。缺失字段、类型不匹配用三值逻辑保守处理：
  只有明确为真（`True`）才匹配，`Unknown` 一律不触发。
- `build_event_trigger_record`：把「事件命中规则」映射成 TASK-03 统一的
  `TriggerRecord`（`origin=event`），共享同一身份/状态/幂等/恢复契约，不伪造调度记录。

安全边界：匹配成功只产生一条 `PENDING` 触发记录，不代表获得执行权限；后续
Proactive / Task 模块消费前必须重新核实有效授权。事件 payload 里即便带
`permission`/`role`/`allow` 等字段也只是普通数据，不产生任何越权效果。
"""

from __future__ import annotations

import copy
import json
import math
import re
import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, Self

from pydantic import Field, field_validator, model_validator

from universal_agent.agent.intelligence.contracts.types import JsonValue, StrictModel
from universal_agent.platform.infrastructure.scheduler.contracts import (
    TriggerOrigin,
    TriggerReason,
    TriggerRecord,
    TriggerStatus,
    event_dedupe_key_for,
    event_trigger_id_for,
    to_utc,
)

# 进程内事件总线上"已接受的外部事件"事件名。它只是分发通知，不是持久化权威：
# 权威事实在 EventStore 的 events.json 里，总线不能替代持久化事件与触发记录。
EVENT_EXTERNAL = "external/event"

MAX_EVENT_PAYLOAD_BYTES = 4096
MAX_EVENT_PAYLOAD_DEPTH = 6
MAX_EVENT_PAYLOAD_KEYS = 64
MAX_EVENT_ID_LENGTH = 128
MAX_EVENT_TYPE_LENGTH = 128
MAX_EVENT_SOURCE_LENGTH = 64
MAX_RULE_INTENT_PAYLOAD_BYTES = 1024
MAX_CONDITION_DEPTH = 8
MAX_CONDITION_NODES = 64

_IDENT_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_FIELD_RE = re.compile(
    r"^(?:payload(?:\.[A-Za-z_][A-Za-z0-9_]*)+|event_type|source|subject|scope)$"
)


def new_event_id() -> str:
    """生成一个事件标识（生产者侧稳定标识由调用方保证；重复投递必须复用原 id）。"""
    return f"evt_{uuid.uuid4().hex}"


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _check_json_bounds(
    value: Any, *, max_bytes: int, max_depth: int, max_keys: int | None = None
) -> Any:
    """限制 JSON 载荷大小、嵌套深度与顶层键数（防超限/嵌套炸弹）。"""
    if isinstance(value, dict) and max_keys is not None and len(value) > max_keys:
        raise ValueError(f"payload has too many top-level keys (max {max_keys})")
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f"payload nesting too deep (max {max_depth})")
        if isinstance(current, dict):
            for item in current.values():
                stack.append((item, depth + 1))
        elif isinstance(current, list):
            for item in current:
                stack.append((item, depth + 1))
        elif isinstance(current, float) and not math.isfinite(current):
            raise ValueError("payload numbers must be finite")
    try:
        encoded = _canonical_json(value).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"payload is not valid JSON: {exc}") from exc
    if len(encoded) > max_bytes:
        raise ValueError(f"payload too large ({len(encoded)} bytes > {max_bytes})")
    return value


def _to_utc(value: datetime | None) -> datetime | None:
    return None if value is None else to_utc(value)


class ExternalEvent(StrictModel):
    """统一外部事件契约。

    严格要求：
    - 未知顶层字段一律拒绝（`StrictModel`）：事件不能自己声明 `permissions`、
      `role`、`grant` 之类字段来"扩权"。
    - 时间统一成带时区的 UTC；naive 时间拒绝。
    - payload 必须是 JSON 对象，序列化后不超过 `MAX_EVENT_PAYLOAD_BYTES`、
      嵌套不超过 `MAX_EVENT_PAYLOAD_DEPTH`、顶层键不超过 `MAX_EVENT_PAYLOAD_KEYS`。
    - `source` 只是来源适配器声明，**不是身份或授权凭据**；规则里的来源限制只用于
      路由/过滤，不授予任何执行权限。
    """

    event_id: str = Field(min_length=1, max_length=MAX_EVENT_ID_LENGTH)
    event_type: str = Field(min_length=1, max_length=MAX_EVENT_TYPE_LENGTH)
    source: str = Field(min_length=1, max_length=MAX_EVENT_SOURCE_LENGTH)
    subject: str | None = Field(default=None, min_length=1, max_length=256)
    occurred_at: datetime
    received_at: datetime
    scope: str = Field(default="local", min_length=1, max_length=64)
    payload: dict[str, JsonValue] = Field(default_factory=dict)
    correlation_id: str | None = Field(default=None, max_length=128)

    @field_validator("event_id", "event_type", "source", "scope")
    @classmethod
    def _safe_ident(cls, value: str, info: Any) -> str:
        if not _IDENT_RE.match(value):
            raise ValueError(f"invalid {info.field_name}: {value!r}")
        return value

    @field_validator("subject", "correlation_id")
    @classmethod
    def _non_blank_optional(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("optional string must not be blank")
        return value

    @field_validator("occurred_at", "received_at", mode="after")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        return to_utc(value)

    @field_validator("payload", mode="after")
    @classmethod
    def _bounded_payload(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        _check_json_bounds(
            value,
            max_bytes=MAX_EVENT_PAYLOAD_BYTES,
            max_depth=MAX_EVENT_PAYLOAD_DEPTH,
            max_keys=MAX_EVENT_PAYLOAD_KEYS,
        )
        return value


def event_content_hash(event: ExternalEvent) -> str:
    """事件不可变内容的规范化哈希（不含 `received_at`，重复投递时间不同不算冲突）。"""

    from hashlib import sha256

    body = {
        "event_id": event.event_id,
        "event_type": event.event_type,
        "source": event.source,
        "subject": event.subject,
        "occurred_at": event.occurred_at.isoformat(),
        "scope": event.scope,
        "payload": event.payload,
        "correlation_id": event.correlation_id,
    }
    return sha256(_canonical_json(body).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ 规则模型


class RuleStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    CANCELLED = "cancelled"


class ConditionOp(StrEnum):
    EQ = "eq"
    NE = "ne"
    GT = "gt"
    GTE = "gte"
    LT = "lt"
    LTE = "lte"
    EXISTS = "exists"
    ALL = "all"
    ANY = "any"
    NOT = "not"


_NUMERIC_OPS = frozenset({ConditionOp.GT, ConditionOp.GTE, ConditionOp.LT, ConditionOp.LTE})
_LEAF_OPS = frozenset({ConditionOp.EQ, ConditionOp.NE, *_NUMERIC_OPS})


def _condition_shape(condition: Condition) -> tuple[int, int]:
    """返回 (深度, 节点数)；迭代实现避免极深嵌套递归爆栈。"""
    max_depth = 0
    nodes = 0
    stack: list[tuple[Condition, int]] = [(condition, 1)]
    while stack:
        current, depth = stack.pop()
        nodes += 1
        if depth > max_depth:
            max_depth = depth
        if current.op in (ConditionOp.ALL, ConditionOp.ANY):
            for child in current.conditions:
                stack.append((child, depth + 1))
        elif current.op is ConditionOp.NOT:
            assert current.condition is not None
            stack.append((current.condition, depth + 1))
    return max_depth, nodes


class Condition(StrictModel):
    """受限条件树节点（判别字段 `op`）。

    合法形状（多填无关字段直接拒绝，不静默忽略）：
    - `eq` / `ne` / `gt` / `gte` / `lt` / `lte`：必须提供 `field` 与 `value`；
      `gt`/`gte`/`lt`/`lte` 的 `value` 必须是有限数值（不接受 bool）。
    - `exists`：只提供 `field`。
    - `all` / `any`：只提供非空 `conditions`（1..32 个子条件）。
    - `not`：只提供 `condition`。

    `field` 只允许事件顶层属性（`event_type`/`source`/`subject`/`scope`）或
    `payload.<key>[.<key>...]`；不允许任意表达式、eval 或函数调用。
    """

    op: ConditionOp
    field: str | None = None
    value: Any = None
    conditions: tuple[Condition, ...] = ()
    condition: Condition | None = None

    @field_validator("field")
    @classmethod
    def _valid_field(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if len(value) > 200 or not _FIELD_RE.match(value):
            raise ValueError(f"invalid condition field path: {value!r}")
        return value

    @model_validator(mode="after")
    def _validate_shape(self) -> Self:
        # 形状校验按“字段是否有实质取值”判断，而非仅看 model_fields_set：
        # 模型 dump 后再校验（TriggerRule 持久化/重载）会带上全部默认字段，
        # 必须保证 dump -> validate 往返稳定；非默认的无关字段仍然一律拒绝。
        if self.op in _LEAF_OPS:
            if self.field is None:
                raise ValueError(f"condition op {self.op.value!r} requires field")
            if "value" not in self.model_fields_set and self.value is None:
                raise ValueError(f"condition op {self.op.value!r} requires value")
            if self.conditions or self.condition is not None:
                raise ValueError("leaf condition must not set conditions/condition")
            if self.op in _NUMERIC_OPS:
                value = self.value
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(f"condition op {self.op.value!r} requires numeric value")
                if isinstance(value, float) and not math.isfinite(value):
                    raise ValueError("numeric condition value must be finite")
            elif not (self.value is None or isinstance(self.value, (str, int, float, bool))):
                raise ValueError("comparison value must be a JSON scalar")
            elif isinstance(self.value, float) and not math.isfinite(self.value):
                raise ValueError("condition value must be finite")
        elif self.op is ConditionOp.EXISTS:
            if self.field is None:
                raise ValueError("condition op 'exists' requires field")
            if self.value is not None or self.conditions or self.condition is not None:
                raise ValueError("exists condition must not set value/conditions/condition")
        elif self.op in (ConditionOp.ALL, ConditionOp.ANY):
            if not self.conditions:
                raise ValueError(f"condition op {self.op.value!r} requires conditions")
            if len(self.conditions) > 32:
                raise ValueError("too many sub-conditions (max 32)")
            if self.field is not None or self.value is not None or self.condition is not None:
                raise ValueError(
                    f"condition op {self.op.value!r} must not set field/value/condition"
                )
        else:  # NOT
            if self.condition is None:
                raise ValueError("condition op 'not' requires condition")
            if self.field is not None or self.value is not None or self.conditions:
                raise ValueError("not condition must not set field/value/conditions")
        depth, nodes = _condition_shape(self)
        if depth > MAX_CONDITION_DEPTH:
            raise ValueError(f"condition tree too deep (max {MAX_CONDITION_DEPTH})")
        if nodes > MAX_CONDITION_NODES:
            raise ValueError(f"condition tree too large (max {MAX_CONDITION_NODES} nodes)")
        return self


Condition.model_rebuild()


_MISSING: Any = object()


def _resolve_field(event: ExternalEvent, field: str) -> Any:
    """从事件解析字段；缺失返回内部哨兵 `_MISSING`。"""
    if field == "event_type":
        return event.event_type
    if field == "source":
        return event.source
    if field == "scope":
        return event.scope
    if field == "subject":
        return _MISSING if event.subject is None else event.subject
    parts = field.split(".")
    if len(parts) < 2 or parts[0] != "payload":
        return _MISSING
    current: Any = event.payload
    for key in parts[1:]:
        if not isinstance(current, dict) or key not in current:
            return _MISSING
        current = current[key]
    return current


def _category(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    return "other"


def _eval_condition(condition: Condition, event: ExternalEvent) -> bool | None:
    """三值求值：True / False / None（未知或类型不匹配，保守处理为不匹配）。"""
    op = condition.op
    if op in (ConditionOp.ALL, ConditionOp.ANY):
        results = [_eval_condition(child, event) for child in condition.conditions]
        if op is ConditionOp.ALL:
            if any(result is False for result in results):
                return False
            if any(result is None for result in results):
                return None
            return True
        if any(result is True for result in results):
            return True
        if any(result is None for result in results):
            return None
        return False
    if op is ConditionOp.NOT:
        assert condition.condition is not None
        inner = _eval_condition(condition.condition, event)
        return None if inner is None else not inner

    assert condition.field is not None
    actual = _resolve_field(event, condition.field)
    if op is ConditionOp.EXISTS:
        return actual is not _MISSING
    if actual is _MISSING:
        return None
    if op in (ConditionOp.EQ, ConditionOp.NE):
        expected = condition.value
        if _category(actual) != _category(expected):
            return None
        equal = actual == expected
        return equal if op is ConditionOp.EQ else not equal
    expected = condition.value
    if _category(actual) != "number" or _category(expected) != "number":
        return None
    if op is ConditionOp.GT:
        return bool(actual > expected)
    if op is ConditionOp.GTE:
        return bool(actual >= expected)
    if op is ConditionOp.LT:
        return bool(actual < expected)
    return bool(actual <= expected)


def evaluate_condition(condition: Condition | None, event: ExternalEvent) -> bool:
    """确定性规则条件求值：只有明确为 `True` 才算匹配（零模型调用、零动态代码）。"""
    if condition is None:
        return True
    return _eval_condition(condition, event) is True


class RateLimit(StrictModel):
    """规则级频率限制：`window_seconds` 窗口内最多触发 `max_triggers` 次。"""

    max_triggers: int = Field(ge=1, le=1000)
    window_seconds: float = Field(gt=0.0, le=2_592_000.0)

    @field_validator("window_seconds")
    @classmethod
    def _finite_window(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("rate limit window must be finite")
        return value


def _bounded_intent_payload(value: dict[str, JsonValue]) -> dict[str, JsonValue]:
    _check_json_bounds(
        value,
        max_bytes=MAX_RULE_INTENT_PAYLOAD_BYTES,
        max_depth=MAX_EVENT_PAYLOAD_DEPTH,
        max_keys=MAX_EVENT_PAYLOAD_KEYS,
    )
    return value


def _normalize_str_tuple(
    value: tuple[str, ...] | None, *, field_name: str
) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not value:
        raise ValueError(f"{field_name} must not be an empty tuple; use null for 'any'")
    cleaned: list[str] = []
    for item in value:
        text = item.strip()
        if not text:
            raise ValueError(f"{field_name} entries must not be blank")
        if len(text) > 256 or not _IDENT_RE.match(text):
            raise ValueError(f"invalid {field_name} entry: {item!r}")
        cleaned.append(text)
    return tuple(sorted(set(cleaned)))


class TriggerRule(StrictModel):
    """一条确定性事件触发规则。

    - `event_types`：必须命中的事件类型集合（精确匹配，至少一个）。
    - `sources` / `subjects`：可选的来源/关联对象白名单；`None` 表示不限。
      注意：来源匹配只是过滤，不是身份认证，不授予权限。
    - `scope`：作用域必须与事件 `scope` **完全相等**；不同作用域不会匹配（防越权）。
    - `condition`：可选结构化条件；`None` 表示类型/来源/对象/作用域命中即匹配。
    - `status`：启用 / 暂停 / 取消；只有 `ACTIVE` 会参与匹配。
    - `cooldown_seconds` / `rate_limit`：规则级冷却与频率限制（持久化运行状态）。
    - `intent`（+ `intent_payload`）：触发后的**服务意图声明**，只是给下游消费方
      的意图标签与参数，不是待执行命令；下游必须重新核实授权。
    - `service_ref` / `authorization_ref`：关联的服务定义/用户授权记录标识，仅用于
      追溯与下游复核，本模块不会据此自动执行任何动作。
    - `version`：规则配置版本；修改规则（语义字段变化）时 +1，触发记录保存创建时
      的 `rule_version`，用于识别旧版本待处理触发。
    """

    id: str = Field(min_length=1, max_length=128)
    event_types: tuple[str, ...] = Field(min_length=1, max_length=32)
    sources: tuple[str, ...] | None = None
    subjects: tuple[str, ...] | None = None
    scope: str = Field(default="local", min_length=1, max_length=64)
    condition: Condition | None = None
    status: RuleStatus = RuleStatus.ACTIVE
    cooldown_seconds: float = Field(default=0.0, ge=0.0, le=31_536_000.0)
    rate_limit: RateLimit | None = None
    intent: str = Field(min_length=1, max_length=128)
    intent_payload: dict[str, JsonValue] = Field(default_factory=dict)
    service_ref: str | None = Field(default=None, max_length=128)
    authorization_ref: str | None = Field(default=None, max_length=128)
    version: int = Field(default=1, ge=1)
    created_at: datetime
    updated_at: datetime

    @field_validator("id", "scope")
    @classmethod
    def _safe_ident(cls, value: str, info: Any) -> str:
        if not _IDENT_RE.match(value):
            raise ValueError(f"invalid {info.field_name}: {value!r}")
        return value

    @field_validator("event_types", mode="after")
    @classmethod
    def _valid_event_types(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned: list[str] = []
        for item in value:
            text = item.strip()
            if not text or len(text) > MAX_EVENT_TYPE_LENGTH or not _IDENT_RE.match(text):
                raise ValueError(f"invalid event_type: {item!r}")
            cleaned.append(text)
        return tuple(sorted(set(cleaned)))

    @field_validator("sources", mode="after")
    @classmethod
    def _valid_sources(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        return _normalize_str_tuple(value, field_name="sources")

    @field_validator("subjects", mode="after")
    @classmethod
    def _valid_subjects(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        return _normalize_str_tuple(value, field_name="subjects")

    @field_validator("cooldown_seconds")
    @classmethod
    def _finite_cooldown(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("cooldown_seconds must be finite")
        return value

    @field_validator("intent_payload", mode="after")
    @classmethod
    def _bounded_payload(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return _bounded_intent_payload(value)

    @field_validator("created_at", "updated_at", mode="after")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        return to_utc(value)


def rule_matches_event(rule: TriggerRule, event: ExternalEvent) -> bool:
    """规则类型/来源/对象/作用域/条件全部命中才返回 True（确定性程序逻辑）。"""
    if rule.scope != event.scope:
        return False
    if event.event_type not in rule.event_types:
        return False
    if rule.sources is not None and event.source not in rule.sources:
        return False
    if rule.subjects is not None and (event.subject is None or event.subject not in rule.subjects):
        return False
    return evaluate_condition(rule.condition, event)


class PublishStatus(StrEnum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"


class PublishResult(StrictModel):
    """事件发布结果：`accepted` 表示本次新接收并持久化；`duplicate` 表示同一事件重复投递。"""

    event: ExternalEvent
    status: PublishStatus

    @property
    def created(self) -> bool:
        return self.status is PublishStatus.ACCEPTED


class EventPublisher(Protocol):
    """事件生产者面向的发布协议（由事件服务实现；World 适配器只依赖这个协议）。"""

    async def publish(self, event: ExternalEvent) -> PublishResult: ...


def build_event_trigger_record(
    event: ExternalEvent, rule: TriggerRule, *, fired_at: datetime
) -> TriggerRecord:
    """把「事件命中规则」生成一条 TASK-03 统一触发记录（尚未落盘，`PENDING`）。

    同一 `(event_id, rule_id, rule_version)` 派生同一个去重键与稳定触发 ID：
    重复处理/重启后不会生成重复记录；同一事件可以合法匹配多条独立规则（不同
    `rule_id` / `rule_version` 得到不同去重键）。
    """
    fired = to_utc(fired_at)
    key = event_dedupe_key_for(event.event_id, rule.id, rule.version)
    payload: dict[str, Any] = {
        "intent": rule.intent,
        "intent_payload": copy.deepcopy(rule.intent_payload),
        "event_type": event.event_type,
        "source": event.source,
        "subject": event.subject,
        "event_payload": copy.deepcopy(event.payload),
        "occurred_at": event.occurred_at.isoformat(),
        "service_ref": rule.service_ref,
        "authorization_ref": rule.authorization_ref,
        # 匹配成功 != 执行授权：下游 Proactive/Task 消费前必须重新核实授权。
        "requires_reauthorization": True,
    }
    return TriggerRecord(
        id=event_trigger_id_for(event.event_id, rule.id, rule.version),
        dedupe_key=key,
        origin=TriggerOrigin.EVENT,
        event_id=event.event_id,
        event_type=event.event_type,
        rule_id=rule.id,
        rule_version=rule.version,
        subject=event.subject,
        trigger_reason=TriggerReason.EVENT_MATCH,
        scheduled_for=event.occurred_at,
        fired_at=fired,
        fire_count=0,
        status=TriggerStatus.PENDING,
        scope=event.scope,
        payload=payload,
        correlation_id=event.correlation_id,
    )


__all__ = [
    "EVENT_EXTERNAL",
    "MAX_CONDITION_DEPTH",
    "MAX_CONDITION_NODES",
    "MAX_EVENT_PAYLOAD_BYTES",
    "MAX_EVENT_PAYLOAD_DEPTH",
    "MAX_EVENT_PAYLOAD_KEYS",
    "Condition",
    "ConditionOp",
    "EventPublisher",
    "ExternalEvent",
    "PublishResult",
    "PublishStatus",
    "RateLimit",
    "RuleStatus",
    "TriggerRule",
    "build_event_trigger_record",
    "evaluate_condition",
    "event_content_hash",
    "new_event_id",
    "rule_matches_event",
]
