"""外部事件与规则的本地持久化（`data_dir/events/`）。

存储布局（单一真相，全部原子写：临时文件 + 替换）：

- `rules.json`：`TriggerRule` 数组（规则定义，含状态与版本）。
- `events.json`：已接受事件台账 `StoredEvent` 数组（事件原文 + 内容哈希 + 处理状态）。
- `state.json`：规则运行状态（冷却 `last_triggered_at` 与频率窗口 `trigger_times`）。

一致性/恢复语义：
- **先持久化事件，再处理**：`publish` 把事件以 `PENDING` 落盘后才会被处理；处理
  过程中为每条命中规则写触发记录（TASK-03 共享触发库、按 `event|rule|v` 去重），
  全部完成后才把事件标 `PROCESSED`。两步之间崩溃 → 重启重新处理该 `PENDING`
  事件：已写过的触发命中同一去重键不会重复生成，未写的规则会补齐，不丢不重。
- **去重作用域与保留期限**：去重键是 `event_id`，作用域为当前保留的事件台账
  （最近 `max_events` 条；`PENDING` 永不因保留策略淘汰，且受 `max_pending_events`
  背压上限约束）。已处理事件超出 `max_events` 时淘汰最旧记录，其去重信息随之
  释放——超出保留期的同 id 重投会被当作新事件（明确文档化的保留策略）。
- **冲突策略**：相同 `event_id` 且不可变内容哈希相同 → 幂等重复（返回 `duplicate`，
  不改写原事实）；相同 `event_id` 但内容不同 → 抛 `EventConflictError` 拒绝新事件，
  已有事实原样保留，绝不静默覆盖。
- **损坏 fail-closed**：规则/事件文件顶层不是合法 JSON 或不是数组、状态文件顶层
  不是对象 → 抛 `EventStateError` 拒绝启动；单条记录 schema 非法、内容哈希不匹配
  或重复 id → 跳过并记入 `load_errors` 与错误日志，不进入可执行规则集合。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import Field, ValidationError, field_validator

from universal_agent.agent.intelligence.contracts.types import StrictModel
from universal_agent.kernel.clock import (
    Clock,
    SystemClock,
)
from universal_agent.platform.events.contracts import (
    ExternalEvent,
    RuleStatus,
    TriggerRule,
    event_content_hash,
)
from universal_agent.platform.infrastructure.scheduler.contracts import to_utc

_LOGGER = logging.getLogger(__name__)


class EventStateError(ValueError):
    """持久化事件/规则状态损坏或不可解析（fail-closed）。"""


class EventConflictError(ValueError):
    """相同 `event_id` 但事件内容不同：拒绝覆盖已接收事实。"""

    def __init__(self, event_id: str) -> None:
        super().__init__(
            f"event {event_id!r} already accepted with different content; "
            "conflicting payload rejected"
        )
        self.event_id = event_id


class EventQueueFullError(RuntimeError):
    """待处理事件积压超过 `max_pending_events`（有界背压，拒绝新事件）。"""


class EventLifecycleStatus(StrEnum):
    PENDING = "pending"
    PROCESSED = "processed"


class StoredEvent(StrictModel):
    """持久化台账中的一条已接受事件。"""

    event: ExternalEvent
    content_hash: str = Field(min_length=1)
    status: EventLifecycleStatus = EventLifecycleStatus.PENDING
    stored_at: datetime
    processed_at: datetime | None = None

    @field_validator("stored_at", "processed_at", mode="after")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        return None if value is None else to_utc(value)


class RuleFire(StrictModel):
    """一次规则触发（按触发 ID 幂等，用于冷却与频率窗口统计）。"""

    trigger_id: str = Field(min_length=1)
    fired_at: datetime

    @field_validator("fired_at", mode="after")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        return to_utc(value)


class RuleRuntimeState(StrictModel):
    """规则运行状态（冷却与频率窗口），随规则版本持久化，重启后继续生效。

    `fires` 按触发 ID 去重并保留每条触发的发生时刻：同一时钟瞬间产生多次触发
    （如 `FrozenClock` 或突发批量事件）不会被合并，频率限制计数准确；崩溃重放
    同一触发 ID 时幂等不重复计数。
    """

    last_triggered_at: datetime | None = None
    fires: list[RuleFire] = Field(default_factory=list)

    @field_validator("last_triggered_at", mode="after")
    @classmethod
    def _aware_optional(cls, value: datetime | None) -> datetime | None:
        return None if value is None else to_utc(value)

    @field_validator("fires", mode="after")
    @classmethod
    def _ordered_fires(cls, value: list[RuleFire]) -> list[RuleFire]:
        by_id: dict[str, RuleFire] = {}
        for item in value:
            by_id[item.trigger_id] = item
        return sorted(by_id.values(), key=lambda item: (item.fired_at, item.trigger_id))

    @property
    def trigger_times(self) -> list[datetime]:
        return [item.fired_at for item in self.fires]


def rule_state_key(rule_id: str, version: int) -> str:
    """运行状态按 rule_id + 版本隔离：规则语义修改（版本+1）后冷却/频率重新计算。"""
    return f"{rule_id}|v{version}"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    # Windows 上目标文件被外部读取方短暂打开时 os.replace 会抛 PermissionError；
    # 有界重试避免瞬时读写竞争被误判为持久化失败（写失败仍会向外抛出）。
    for attempt in range(10):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.02 * (attempt + 1))


class EventStore:
    """外部事件、规则与规则运行状态的本地存储（同步、线程安全）。"""

    def __init__(
        self,
        events_dir: Path,
        *,
        clock: Clock | None = None,
        max_events: int = 1000,
        max_pending_events: int = 500,
        max_runtime_times: int = 1000,
    ) -> None:
        if max_events < 1:
            raise ValueError("max_events must be >= 1")
        if max_pending_events < 1:
            raise ValueError("max_pending_events must be >= 1")
        if max_pending_events > max_events:
            raise ValueError("max_pending_events must be <= max_events")
        if max_runtime_times < 1:
            raise ValueError("max_runtime_times must be >= 1")
        self.events_dir = events_dir
        self.rules_path = events_dir / "rules.json"
        self.events_path = events_dir / "events.json"
        self.state_path = events_dir / "state.json"
        self.max_events = max_events
        self.max_pending_events = max_pending_events
        self.max_runtime_times = max_runtime_times
        self._clock = clock or SystemClock()
        self._lock = threading.RLock()
        self._loaded = False
        self._rules: dict[str, TriggerRule] = {}
        self._events: dict[str, StoredEvent] = {}
        self._states: dict[str, RuleRuntimeState] = {}
        self._load_errors: list[str] = []

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def load_errors(self) -> tuple[str, ...]:
        return tuple(self._load_errors)

    # ------------------------------------------------------------ 加载 / 保存

    def load(self) -> None:
        with self._lock:
            if self._loaded:
                return
            if self.rules_path.exists():
                for index, item in enumerate(self._read_json_array(self.rules_path, label="rules")):
                    try:
                        rule = TriggerRule.model_validate(item)
                    except ValidationError as exc:
                        self._record_load_error(f"{self.rules_path.name}[{index}]: {exc}")
                        continue
                    if rule.id in self._rules:
                        self._record_load_error(
                            f"{self.rules_path.name}[{index}]: duplicate rule id "
                            f"{rule.id!r} ignored"
                        )
                        continue
                    self._rules[rule.id] = rule
            if self.events_path.exists():
                for index, item in enumerate(
                    self._read_json_array(self.events_path, label="events")
                ):
                    try:
                        stored = StoredEvent.model_validate(item)
                    except ValidationError as exc:
                        self._record_load_error(f"{self.events_path.name}[{index}]: {exc}")
                        continue
                    if event_content_hash(stored.event) != stored.content_hash:
                        self._record_load_error(
                            f"{self.events_path.name}[{index}]: content hash mismatch for "
                            f"event {stored.event.event_id!r} ignored"
                        )
                        continue
                    if stored.event.event_id in self._events:
                        self._record_load_error(
                            f"{self.events_path.name}[{index}]: duplicate event id "
                            f"{stored.event.event_id!r} ignored"
                        )
                        continue
                    self._events[stored.event.event_id] = stored
            if self.state_path.exists():
                raw = self._read_json_object(self.state_path, label="state")
                for key, item in raw.items():
                    try:
                        state = RuleRuntimeState.model_validate(item)
                    except ValidationError as exc:
                        self._record_load_error(f"{self.state_path.name}[{key}]: {exc}")
                        continue
                    self._states[key] = RuleRuntimeState(
                        last_triggered_at=state.last_triggered_at,
                        fires=state.fires[-self.max_runtime_times :],
                    )
            self._loaded = True

    def _record_load_error(self, message: str) -> None:
        self._load_errors.append(message)
        _LOGGER.error("invalid persisted event state skipped: %s", message)

    def _read_json_array(self, path: Path, *, label: str) -> list[Any]:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise EventStateError(f"cannot read {label} file {path}: {exc}") from exc
        if not text.strip():
            return []
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise EventStateError(f"{label} file is not valid JSON: {path}") from exc
        if not isinstance(raw, list):
            raise EventStateError(f"{label} file must be a JSON array: {path}")
        return raw

    def _read_json_object(self, path: Path, *, label: str) -> dict[str, Any]:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise EventStateError(f"cannot read {label} file {path}: {exc}") from exc
        if not text.strip():
            return {}
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise EventStateError(f"{label} file is not valid JSON: {path}") from exc
        if not isinstance(raw, dict):
            raise EventStateError(f"{label} file must be a JSON object: {path}")
        return raw

    def _write_rules_unlocked(self) -> None:
        payload = [rule.model_dump(mode="json") for rule in self._rules.values()]
        _atomic_write_text(self.rules_path, json.dumps(payload, ensure_ascii=False, indent=2))

    def _write_events_unlocked(self) -> None:
        payload = [stored.model_dump(mode="json") for stored in self._events.values()]
        _atomic_write_text(self.events_path, json.dumps(payload, ensure_ascii=False, indent=2))

    def _write_state_unlocked(self) -> None:
        payload = {key: state.model_dump(mode="json") for key, state in self._states.items()}
        _atomic_write_text(self.state_path, json.dumps(payload, ensure_ascii=False, indent=2))

    # ------------------------------------------------------------ 规则 CRUD

    def get_rule(self, rule_id: str) -> TriggerRule | None:
        with self._lock:
            self.load()
            return self._rules.get(rule_id)

    def list_rules(self, *, status: RuleStatus | None = None) -> list[TriggerRule]:
        with self._lock:
            self.load()
            items = [
                rule for rule in self._rules.values() if status is None or rule.status is status
            ]
            items.sort(key=lambda r: r.id)
            return items

    def add_rule(self, rule: TriggerRule) -> TriggerRule:
        with self._lock:
            self.load()
            if rule.id in self._rules:
                raise ValueError(f"rule {rule.id!r} already exists")
            self._rules[rule.id] = rule
            self._write_rules_unlocked()
            return rule

    def put_rule(self, rule: TriggerRule) -> TriggerRule:
        with self._lock:
            self.load()
            if rule.id not in self._rules:
                raise KeyError(rule.id)
            self._rules[rule.id] = rule
            self._write_rules_unlocked()
            return rule

    def pause_rule(self, rule_id: str, *, now: datetime) -> TriggerRule:
        with self._lock:
            self.load()
            rule = self._rules.get(rule_id)
            if rule is None:
                raise KeyError(rule_id)
            if rule.status is RuleStatus.CANCELLED:
                raise ValueError(f"cannot pause cancelled rule {rule_id!r}")
            if rule.status is RuleStatus.PAUSED:
                return rule
            updated = TriggerRule.model_validate(
                {
                    **rule.model_dump(),
                    "status": RuleStatus.PAUSED,
                    "updated_at": to_utc(now),
                }
            )
            self._rules[rule_id] = updated
            self._write_rules_unlocked()
            return updated

    def resume_rule(self, rule_id: str, *, now: datetime) -> TriggerRule:
        with self._lock:
            self.load()
            rule = self._rules.get(rule_id)
            if rule is None:
                raise KeyError(rule_id)
            if rule.status is RuleStatus.CANCELLED:
                raise ValueError(f"cannot resume cancelled rule {rule_id!r}")
            if rule.status is RuleStatus.ACTIVE:
                return rule
            updated = TriggerRule.model_validate(
                {
                    **rule.model_dump(),
                    "status": RuleStatus.ACTIVE,
                    "updated_at": to_utc(now),
                }
            )
            self._rules[rule_id] = updated
            self._write_rules_unlocked()
            return updated

    def cancel_rule(self, rule_id: str, *, now: datetime) -> bool:
        with self._lock:
            self.load()
            rule = self._rules.get(rule_id)
            if rule is None or rule.status is RuleStatus.CANCELLED:
                return False
            updated = TriggerRule.model_validate(
                {
                    **rule.model_dump(),
                    "status": RuleStatus.CANCELLED,
                    "updated_at": to_utc(now),
                }
            )
            self._rules[rule_id] = updated
            self._write_rules_unlocked()
            return True

    # ------------------------------------------------------------ 事件台账

    def get_event(self, event_id: str) -> StoredEvent | None:
        with self._lock:
            self.load()
            return self._events.get(event_id)

    def list_events(self, *, status: EventLifecycleStatus | None = None) -> list[StoredEvent]:
        with self._lock:
            self.load()
            items = [
                stored
                for stored in self._events.values()
                if status is None or stored.status is status
            ]
            items.sort(key=lambda s: (s.stored_at, s.event.received_at, s.event.event_id))
            return items

    def publish(self, event: ExternalEvent, *, now: datetime) -> tuple[StoredEvent, bool]:
        """接收并持久化一个事件。返回 `(stored, created)`。

        - 同 event_id + 同内容哈希 → 返回已有记录，`created=False`（幂等重复）；
        - 同 event_id + 不同内容 → 抛 `EventConflictError`（拒绝覆盖）；
        - 待处理积压达到 `max_pending_events` → 抛 `EventQueueFullError`（有界背压）。
        """
        with self._lock:
            self.load()
            moment = to_utc(now)
            content_hash = event_content_hash(event)
            existing = self._events.get(event.event_id)
            if existing is not None:
                if existing.content_hash == content_hash:
                    return existing, False
                raise EventConflictError(event.event_id)
            pending = sum(
                1
                for stored in self._events.values()
                if stored.status is EventLifecycleStatus.PENDING
            )
            if pending >= self.max_pending_events:
                raise EventQueueFullError(
                    f"pending event queue is full ({self.max_pending_events})"
                )
            stored = StoredEvent(
                event=event,
                content_hash=content_hash,
                status=EventLifecycleStatus.PENDING,
                stored_at=moment,
            )
            self._events[event.event_id] = stored
            self._prune_events_unlocked()
            self._write_events_unlocked()
            return stored, True

    def mark_event_processed(self, event_id: str, *, now: datetime) -> StoredEvent:
        with self._lock:
            self.load()
            stored = self._events.get(event_id)
            if stored is None:
                raise KeyError(event_id)
            if stored.status is EventLifecycleStatus.PROCESSED:
                return stored
            updated = stored.model_copy(
                update={
                    "status": EventLifecycleStatus.PROCESSED,
                    "processed_at": to_utc(now),
                }
            )
            self._events[event_id] = updated
            self._prune_events_unlocked()
            self._write_events_unlocked()
            return updated

    def _prune_events_unlocked(self) -> None:
        """有界保留：淘汰最旧的已处理事件；PENDING 永不淘汰（由背压上限约束）。"""
        if len(self._events) <= self.max_events:
            return
        processed = [
            stored
            for stored in self._events.values()
            if stored.status is EventLifecycleStatus.PROCESSED
        ]
        processed.sort(key=lambda s: (s.processed_at or s.stored_at, s.event.event_id))
        overflow = len(self._events) - self.max_events
        for old in processed[:overflow]:
            self._events.pop(old.event.event_id, None)

    # ------------------------------------------------------------ 规则运行状态

    def get_rule_state(self, key: str) -> RuleRuntimeState:
        with self._lock:
            self.load()
            state = self._states.get(key)
            if state is None:
                return RuleRuntimeState()
            return state.model_copy(deep=True)

    def record_rule_fire(
        self,
        key: str,
        *,
        trigger_id: str,
        at: datetime,
        window_seconds: float | None = None,
    ) -> RuleRuntimeState:
        """幂等记录一次规则触发（按 `trigger_id` 去重；用于冷却/频率窗口）。

        同一触发 ID 重复登记直接返回现有状态（崩溃重放不重复计数）；同一时刻的
        多条不同触发各自保留，频率窗口计数不受时间分辨率影响。
        """
        with self._lock:
            self.load()
            moment = to_utc(at)
            existing = self._states.get(key) or RuleRuntimeState()
            if any(item.trigger_id == trigger_id for item in existing.fires):
                return existing.model_copy(deep=True)
            fires = sorted(
                [*existing.fires, RuleFire(trigger_id=trigger_id, fired_at=moment)],
                key=lambda item: (item.fired_at, item.trigger_id),
            )
            if window_seconds is not None:
                cutoff = moment - timedelta(seconds=window_seconds)
                fires = [item for item in fires if item.fired_at > cutoff]
            fires = fires[-self.max_runtime_times :]
            last = (
                moment
                if existing.last_triggered_at is None
                else max(existing.last_triggered_at, moment)
            )
            updated = RuleRuntimeState(last_triggered_at=last, fires=fires)
            self._states[key] = updated
            self._write_state_unlocked()
            return updated.model_copy(deep=True)

    def prune_rule_states(self, valid_keys: set[str]) -> bool:
        with self._lock:
            self.load()
            stale = [key for key in self._states if key not in valid_keys]
            for key in stale:
                self._states.pop(key, None)
            if stale:
                self._write_state_unlocked()
            return bool(stale)


__all__ = [
    "EventConflictError",
    "EventLifecycleStatus",
    "EventQueueFullError",
    "EventStateError",
    "EventStore",
    "RuleFire",
    "RuleRuntimeState",
    "StoredEvent",
    "rule_state_key",
]
