"""外部事件触发服务：事件接入、规则匹配、持久化触发与常驻循环。

处理顺序（`tick`）：

1. **恢复阶段**：扫描事件来源 `PENDING` 触发记录，若对应规则缺失/版本不匹配/已暂停/
   已取消 → 取消为 `CANCELLED`（旧版本待处理触发得到正确处置）；清理已失效的规则
   运行状态（旧版本冷却/频率状态）。规则文件/事件文件损坏按 fail-closed 在启动时
   由 `EventStore` 拒绝或跳过非法单条。
2. **事件处理阶段**：按持久化顺序取最多 `max_events_per_tick` 条 `PENDING` 事件，
   对全部 `ACTIVE` 规则做确定性匹配（类型/来源/对象/作用域/条件，零模型调用）：
   - 命中且触发记录尚不存在 → 检查冷却/频率限制 → 生成 TASK-03 共享 `TriggerRecord`
     （`origin=event`，去重键 `event|{event_id}|{rule_id}|v{rule_version}`）落盘 →
     幂等记录规则运行状态；
   - 已有同一去重键触发记录（崩溃重放）→ 不重复生成，只幂等修复运行状态；
   - 一事件可命中多条独立规则，各自产生独立触发记录；
   - 全部规则处理完后才把事件标 `PROCESSED`（触发记录先落盘，事件状态后推进；
     两步之间崩溃会在重启后重放该事件，靠去重保证不丢不重）。
3. **安全边界**：匹配成功只产生 `PENDING` 触发记录，**不执行**任何动作：不调用
   模型、不创建 Goal、不操作设备、不修改外部资源、不扩大授权。下游 Proactive /
   Task 消费者必须重新核实有效授权；没有注册事件消费者时触发记录保持 `PENDING`。

反馈/有界性：本服务自身不产生新外部事件、不直接调用触发消费者，因此不会形成
"事件→触发→事件"的自激循环；每轮处理事件数有上限（`max_events_per_tick`），
待处理事件积压有背压上限（`max_pending_events`），触发记录由共享 `SchedulerStore`
做待处理/终态历史有界保留。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.clock import Clock, SystemClock
from universal_agent.agent.kernel.types.clock import sleep as clock_sleep
from universal_agent.platform.events.contracts import (
    EVENT_EXTERNAL,
    ExternalEvent,
    PublishResult,
    PublishStatus,
    RuleStatus,
    TriggerRule,
    build_event_trigger_record,
    rule_matches_event,
)
from universal_agent.platform.events.store import (
    EventLifecycleStatus,
    EventStore,
    StoredEvent,
    rule_state_key,
)
from universal_agent.platform.infrastructure.scheduler.contracts import (
    TriggerOrigin,
    TriggerRecord,
    TriggerStatus,
    event_dedupe_key_for,
    to_utc,
)
from universal_agent.platform.infrastructure.scheduler.store import SchedulerStore

_LOGGER = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL_S = 1.0
DEFAULT_MAX_EVENTS_PER_TICK = 100

_MODIFIABLE_RULE_FIELDS = frozenset(
    {
        "event_types",
        "sources",
        "subjects",
        "scope",
        "condition",
        "cooldown_seconds",
        "rate_limit",
        "intent",
        "intent_payload",
        "service_ref",
        "authorization_ref",
    }
)


class EventTriggerService:
    """外部事件接入与确定性触发服务（可独立启停的常驻组件）。"""

    def __init__(
        self,
        store: EventStore,
        trigger_store: SchedulerStore,
        bus: TypedEventBus,
        *,
        clock: Clock | None = None,
        interval_s: float = DEFAULT_POLL_INTERVAL_S,
        max_events_per_tick: int = DEFAULT_MAX_EVENTS_PER_TICK,
        fault_hook: Callable[[StoredEvent], None] | None = None,
    ) -> None:
        if max_events_per_tick < 1:
            raise ValueError("max_events_per_tick must be >= 1")
        if interval_s <= 0:
            raise ValueError("interval_s must be > 0")
        self._store = store
        self._trigger_store = trigger_store
        self._bus = bus
        self._clock = clock or SystemClock()
        self._interval_s = interval_s
        self._max_events_per_tick = max_events_per_tick
        self._fault_hook = fault_hook
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._unsubscribe: Callable[[], None] | None = None
        self._tick_lock = asyncio.Lock()
        self.last_error: str | None = None
        # 观测计数（不承载业务状态）
        self.published_events = 0
        self.processed_events = 0
        self.created_triggers = 0
        self.bus_events_seen = 0

    @property
    def store(self) -> EventStore:
        return self._store

    @property
    def trigger_store(self) -> SchedulerStore:
        return self._trigger_store

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def running(self) -> bool:
        return self._running

    @property
    def subscribed_listener_count(self) -> int:
        return self._bus.listener_count(EVENT_EXTERNAL)

    # ------------------------------------------------------------ 生命周期

    def start(self) -> None:
        """启动常驻循环并订阅外部事件通知；幂等，不重复注册订阅者。

        持久化状态损坏时（`EventStateError` / `SchedulerStateError`）直接抛出，
        由 `RuntimeLifecycle.start()` 的启动失败路径清理已启动组件。
        """
        if self._task is not None and not self._task.done():
            return
        self._store.load()
        self._trigger_store.load()
        # 若上一轮异常未 stop，先撤掉旧订阅再注册，避免订阅者叠加。
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        self._unsubscribe = self._bus.on(EVENT_EXTERNAL, self._on_external_event)
        self._running = True
        self._reconcile_sync(to_utc(self._clock.now()))
        self._task = asyncio.create_task(self._loop(), name="event-trigger-service")

    async def stop(self) -> None:
        """停止循环并解除总线订阅；可重复调用，不遗留订阅或后台任务。"""
        self._running = False
        unsubscribe = self._unsubscribe
        self._unsubscribe = None
        if unsubscribe is not None:
            with contextlib.suppress(Exception):
                unsubscribe()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _loop(self) -> None:
        while self._running:
            try:
                await self.tick()
            except Exception:
                _LOGGER.exception("event trigger tick failed")
            await clock_sleep(self._clock, self._interval_s)

    async def _on_external_event(self, payload: Any) -> None:
        """事件总线订阅者：只做进程内观测，不承担持久化权威（权威在 EventStore）。"""
        if isinstance(payload, ExternalEvent):
            self.bus_events_seen += 1

    # ------------------------------------------------------------ 事件接入

    async def publish(self, event: ExternalEvent) -> PublishResult:
        """接收一个已校验的外部事件：持久化台账 → 进程内总线通知。

        返回 `accepted`（新接收）或 `duplicate`（同 id 同内容幂等重复）；
        同 id 不同内容抛 `EventConflictError`，积压满抛 `EventQueueFullError`。
        """
        now = self._clock.now()
        stored, created = await asyncio.to_thread(self._store.publish, event, now=now)
        if created:
            self.published_events += 1
            failures_before = len(self._bus.failures)
            try:
                await self._bus.emit(EVENT_EXTERNAL, event)
            except Exception as exc:  # pragma: no cover - TypedEventBus 隔离异常
                self.last_error = f"bus_emit_error: {type(exc).__name__}: {exc}"
            else:
                if len(self._bus.failures) > failures_before:
                    failure = self._bus.failures[-1]
                    self.last_error = f"bus_handler_error: {failure.error.__class__.__name__}"
            return PublishResult(event=stored.event, status=PublishStatus.ACCEPTED)
        return PublishResult(event=stored.event, status=PublishStatus.DUPLICATE)

    # ------------------------------------------------------------ 规则管理

    def add_rule(self, rule: TriggerRule) -> TriggerRule:
        stored = self._store.add_rule(rule)
        self._prune_rule_states()
        return stored

    def get_rule(self, rule_id: str) -> TriggerRule | None:
        return self._store.get_rule(rule_id)

    def list_rules(self, *, status: RuleStatus | None = None) -> list[TriggerRule]:
        return self._store.list_rules(status=status)

    def modify_rule(self, rule_id: str, **changes: Any) -> TriggerRule:
        """修改规则语义字段：校验新规则 → 版本 +1 落盘 → 取消旧版本待处理触发。"""
        unknown = set(changes) - _MODIFIABLE_RULE_FIELDS
        if unknown:
            raise ValueError(f"cannot modify rule fields: {sorted(unknown)}")
        existing = self._store.get_rule(rule_id)
        if existing is None:
            raise KeyError(rule_id)
        if existing.status is RuleStatus.CANCELLED:
            raise ValueError(f"cannot modify cancelled rule {rule_id!r}")
        now = to_utc(self._clock.now())
        candidate_data = existing.model_dump()
        candidate_data.update(changes)
        candidate = TriggerRule.model_validate(candidate_data)
        if candidate == existing:
            return existing
        updated = TriggerRule.model_validate(
            {
                **candidate.model_dump(),
                "version": existing.version + 1,
                "updated_at": now,
            }
        )
        self._store.put_rule(updated)
        self._trigger_store.cancel_pending_for_rule(rule_id, now=now, detail="rule_modified")
        self._prune_rule_states()
        return updated

    def pause_rule(self, rule_id: str) -> TriggerRule:
        now = to_utc(self._clock.now())
        updated = self._store.pause_rule(rule_id, now=now)
        self._trigger_store.cancel_pending_for_rule(rule_id, now=now, detail="rule_paused")
        return updated

    def resume_rule(self, rule_id: str) -> TriggerRule:
        now = to_utc(self._clock.now())
        return self._store.resume_rule(rule_id, now=now)

    def cancel_rule(self, rule_id: str) -> bool:
        now = to_utc(self._clock.now())
        changed = self._store.cancel_rule(rule_id, now=now)
        if changed:
            self._trigger_store.cancel_pending_for_rule(rule_id, now=now, detail="rule_cancelled")
            self._prune_rule_states()
        return changed

    def list_triggers(
        self,
        *,
        rule_id: str | None = None,
        status: TriggerStatus | None = None,
    ) -> list[TriggerRecord]:
        return self._trigger_store.list_triggers(
            origin=TriggerOrigin.EVENT, rule_id=rule_id, status=status
        )

    def stale_triggers(self) -> list[TriggerRecord]:
        """当前 `PENDING` 但规则缺失/版本不匹配/非启用的事件触发记录。"""
        pending = self._trigger_store.list_triggers(
            origin=TriggerOrigin.EVENT, status=TriggerStatus.PENDING
        )
        stale: list[TriggerRecord] = []
        for trigger in pending:
            rule = self._store.get_rule(trigger.rule_id) if trigger.rule_id else None
            if self._stale_detail(rule, trigger) is not None:
                stale.append(trigger)
        return stale

    # ------------------------------------------------------------ 核心 tick

    async def tick(self) -> int:
        """跑一轮：恢复过期事件触发 → 处理有界数量待处理事件。返回新生成触发数。"""
        async with self._tick_lock:
            now = self._clock.now()
            await asyncio.to_thread(self._store.load)
            await asyncio.to_thread(self._trigger_store.load)
            await asyncio.to_thread(self._reconcile_sync, now)
            return await self._process_pending_events(now)

    def _stale_detail(self, rule: TriggerRule | None, trigger: TriggerRecord) -> str | None:
        if rule is None:
            return "rule_missing"
        if rule.version != trigger.rule_version:
            return "rule_version_mismatch"
        if rule.status is RuleStatus.PAUSED:
            return "rule_paused"
        if rule.status is RuleStatus.CANCELLED:
            return "rule_cancelled"
        return None

    def _reconcile_sync(self, now: datetime) -> None:
        """同步恢复阶段：取消过期事件触发 + 清理失效规则运行状态。"""
        rules = self._store.list_rules()
        valid_keys = {
            rule_state_key(rule.id, rule.version)
            for rule in rules
            if rule.status is not RuleStatus.CANCELLED
        }
        self._store.prune_rule_states(valid_keys)
        pending = self._trigger_store.list_triggers(
            origin=TriggerOrigin.EVENT, status=TriggerStatus.PENDING
        )
        rules_by_id = {rule.id: rule for rule in rules}
        for trigger in pending:
            rule = rules_by_id.get(trigger.rule_id or "")
            detail = self._stale_detail(rule, trigger)
            if detail is None:
                continue
            try:
                self._trigger_store.transition_trigger(
                    trigger.id,
                    TriggerStatus.CANCELLED,
                    now=now,
                    detail=detail,
                )
            except (KeyError, ValueError) as exc:
                _LOGGER.warning("cannot cancel stale event trigger %s: %s", trigger.id, exc)

    def _prune_rule_states(self) -> None:
        rules = self._store.list_rules()
        valid_keys = {
            rule_state_key(rule.id, rule.version)
            for rule in rules
            if rule.status is not RuleStatus.CANCELLED
        }
        self._store.prune_rule_states(valid_keys)

    async def _process_pending_events(self, now: datetime) -> int:
        created_total = 0
        pending = await asyncio.to_thread(
            self._store.list_events, status=EventLifecycleStatus.PENDING
        )
        for stored in pending[: self._max_events_per_tick]:
            try:
                created = await self._process_one(stored.event, now)
            except Exception as exc:
                # 异常事件/处理失败隔离：记录错误、保留 PENDING（后续轮次可重试），
                # 不阻断同一轮其他合法事件的处理。
                self.last_error = f"process_event_error: {type(exc).__name__}: {exc}"
                _LOGGER.exception("failed to process event %s", stored.event.event_id)
                continue
            created_total += created
            # 故障注入点：触发记录已落盘、事件仍为 PENDING（事件状态尚未推进）。
            # 这里刻意放在隔离分支之外：模拟进程崩溃时异常必须向外传播。
            if self._fault_hook is not None:
                self._fault_hook(stored)
            await asyncio.to_thread(
                self._store.mark_event_processed, stored.event.event_id, now=now
            )
            self.processed_events += 1
        self.created_triggers += created_total
        return created_total

    async def _process_one(self, event: ExternalEvent, now: datetime) -> int:
        created = 0
        rules = await asyncio.to_thread(self._store.list_rules, status=RuleStatus.ACTIVE)
        for rule in rules:
            # 规则求值必须确定性且不抛异常；若因坏数据/缺陷抛出，让异常向上传播：
            # 事件保持 PENDING 以便重试与排查，不影响同轮其他事件（见 _process_pending_events）。
            if not rule_matches_event(rule, event):
                continue
            dedupe_key = event_dedupe_key_for(event.event_id, rule.id, rule.version)
            state_key = rule_state_key(rule.id, rule.version)
            window = rule.rate_limit.window_seconds if rule.rate_limit is not None else None
            existing = await asyncio.to_thread(
                self._trigger_store.find_trigger_by_dedupe, dedupe_key
            )
            if existing is not None:
                # 崩溃重放/重复扫描：触发记录已存在，不重复生成；幂等修复运行状态。
                await asyncio.to_thread(
                    self._store.record_rule_fire,
                    state_key,
                    trigger_id=existing.id,
                    at=existing.fired_at,
                    window_seconds=window,
                )
                continue
            # 匹配后再核对一次规则当前状态，避免暂停/修改/取消与处理的竞态。
            fresh = await asyncio.to_thread(self._store.get_rule, rule.id)
            if (
                fresh is None
                or fresh.version != rule.version
                or fresh.status is not RuleStatus.ACTIVE
            ):
                continue
            state = await asyncio.to_thread(self._store.get_rule_state, state_key)
            if rule.cooldown_seconds > 0 and state.last_triggered_at is not None:
                elapsed = (now - state.last_triggered_at).total_seconds()
                if elapsed < rule.cooldown_seconds:
                    continue
            if rule.rate_limit is not None:
                cutoff = now - timedelta(seconds=rule.rate_limit.window_seconds)
                in_window = sum(1 for item in state.trigger_times if item > cutoff)
                if in_window >= rule.rate_limit.max_triggers:
                    continue
            record = build_event_trigger_record(event, rule, fired_at=now)
            stored_trigger, was_created = await asyncio.to_thread(
                self._trigger_store.record_trigger, record
            )
            await asyncio.to_thread(
                self._store.record_rule_fire,
                state_key,
                trigger_id=stored_trigger.id,
                at=stored_trigger.fired_at,
                window_seconds=window,
            )
            if was_created:
                created += 1
        return created


__all__ = [
    "DEFAULT_MAX_EVENTS_PER_TICK",
    "DEFAULT_POLL_INTERVAL_S",
    "EventTriggerService",
]
