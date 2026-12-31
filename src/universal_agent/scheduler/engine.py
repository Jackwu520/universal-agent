"""统一调度引擎：单循环、持久化触发、恢复与受控消费者。

执行顺序（`tick`）：

1. **恢复阶段**：扫描持久化的 `PENDING` 触发记录，识别过期记录（定义已修改/取消/暂停/
   丢失）并取消；若触发记录已落盘但对应的调度状态尚未推进（写触发记录与推进之间的
   崩溃边界），按该触发实例补完调度推进，不重复生成触发记录。
2. **到期推进阶段**：对活动调度定义按错过策略计算到期实例：先逐条持久化触发记录
   （`record_trigger`，原子重写 `triggers.json`），再推进调度定义（`advance_schedule`，
   原子重写 `schedules.json`）。两步之间可注入 `fault_hook` 模拟进程崩溃（测试用）。
3. **派发阶段**：把 `PENDING` 触发交给对应类别的消费者：
   - `REMINDER`：内置消费者走现有通知路径（`notice_bus.emit(EVENT_NOTICE, ...)`），
     emit 返回后把触发记录标记 `PROCESSED`（**只表示已派发到事件总线，不等同于
     用户已收到通知**；可靠通知投递是 TASK-09 的范围）。
   - `TASK` / `HEARTBEAT`：默认**没有**内置消费者，触发记录保持 `PENDING`，供未来
     统一任务/认知检查接入消费；测试或上层可用 `register_consumer` 注入受控消费者，
     或通过 `confirm/skip/cancel/fail_trigger` 显式处理。
   - 消费者返回 `None`/`PROCESSED` → 确认；`SKIPPED` → 跳过；`CANCELLED` → 取消；
     `FAILED` → 异常；抛异常 → 记录 `FAILED` 并把错误写入 `last_error`（不自动重试）。
   - 事件触发（`origin=EVENT`）：交给 `register_event_consumer` 注册的消费者；未注册、
     或未通过其 `accepts` 认领过滤的触发记录保持 `PENDING`，不会被越权消费或吞掉。

调度器本身**不知道模型、工具、Goal 或外部世界**：它只回答"何时触发"。触发之后
TASK/HEARTBEAT 是否调模型、建目标、执行外部操作由未来授权消费者决定，本期不存在
一条从定时器直接绕过权限执行外部动作的路径。
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any

from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.clock import (
    Clock,
    SystemClock,
)
from universal_agent.kernel.poll import poll_loop, start_poll, stop_poll
from universal_agent.scheduler.contracts import (
    EVENT_NOTICE,
    MissedPolicy,
    ReminderNotice,
    ScheduleDefinition,
    ScheduleKind,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleType,
    TriggerOrigin,
    TriggerRecord,
    TriggerStatus,
    build_trigger_record,
    initial_next_fire,
    is_stale_schedule_trigger,
    next_future_after,
    plan_due,
    to_utc,
)
from universal_agent.scheduler.store import ScheduleChanged, SchedulerStore

_LOGGER = logging.getLogger(__name__)

POLL_INTERVAL_S = 1.0

TriggerOutcome = TriggerStatus | tuple[TriggerStatus, str] | None
TriggerConsumer = Callable[[TriggerRecord], Awaitable[TriggerOutcome]]
PromptSpawner = Callable[[Coroutine[Any, Any, None]], asyncio.Task[None]]


def _normalize_outcome(outcome: TriggerOutcome) -> tuple[TriggerStatus, str | None]:
    if outcome is None:
        return TriggerStatus.PROCESSED, None
    if isinstance(outcome, TriggerStatus):
        if outcome is TriggerStatus.PENDING:
            raise ValueError("consumer cannot return PENDING")
        return outcome, None
    if isinstance(outcome, tuple) and len(outcome) == 2:
        status_obj, detail_obj = outcome
        if not isinstance(status_obj, TriggerStatus) or status_obj is TriggerStatus.PENDING:
            raise ValueError(f"invalid consumer status: {status_obj!r}")
        if not isinstance(detail_obj, str):
            raise ValueError("consumer detail must be a string")
        return status_obj, detail_obj
    raise ValueError(f"invalid consumer outcome: {outcome!r}")


class UnifiedScheduler:
    """统一调度服务：REMINDER / TASK / HEARTBEAT 共用同一循环与持久化。"""

    def __init__(
        self,
        store: SchedulerStore,
        bus: TypedEventBus,
        *,
        clock: Clock | None = None,
        interval_s: float = POLL_INTERVAL_S,
        consumers: Mapping[ScheduleKind, TriggerConsumer] | None = None,
        fault_hook: Callable[[TriggerRecord], None] | None = None,
        maintenance: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._store = store
        self._bus = bus
        self._clock = clock or SystemClock()
        self._interval_s = interval_s
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self.last_error: str | None = None
        self.fired_count = 0
        self._fault_hook = fault_hook
        # TASK-09：通知维护（重试/稍后提醒/汇总/裁剪）复用同一调度循环的空闲 tick，
        # 不新增后台循环、也不往持久化 schedules.json 里塞维护用假任务。
        self._maintenance = maintenance
        # 串行化 tick：后台循环与外部显式 tick 并发时，避免同一触发实例被派发两次
        # （触发记录的 dedupe 保证记录不重复，这里再保证派发阶段也不重入）。
        self._tick_lock = asyncio.Lock()
        # 只用于本进程串行化同一计划的补偿轮次；防重依据是磁盘上的认领，不是此表。
        self._active_prompts: dict[str, str] = {}
        self._spawn_prompt: PromptSpawner | None = None
        self._require_prompt_root = False
        self._consumers: dict[ScheduleKind, TriggerConsumer] = {
            ScheduleKind.REMINDER: self._dispatch_reminder
        }
        if consumers:
            self._consumers.update(consumers)
        # 事件来源触发（origin=EVENT）的下游消费者：默认没有，触发记录保持 PENDING
        # 供未来 Proactive / Task 模块在重新核实授权后消费；与时间触发共用同一派发
        # 契约（TriggerConsumer / TriggerOutcome 归一化 / 失败隔离 / 终态迁移）。
        self._event_consumer: TriggerConsumer | None = None
        # 可选的认领过滤：返回 False 的事件触发不交给该消费者，保持 PENDING（例如
        # Heartbeat 只认领载荷里绑定了心跳任务的事件，无关事件继续等待合法消费者）。
        self._event_consumer_accepts: Callable[[TriggerRecord], bool] | None = None

    @property
    def scheduler_store(self) -> SchedulerStore:
        return self._store

    @property
    def clock(self) -> Clock:
        return self._clock

    def register_consumer(
        self,
        kind: ScheduleKind,
        consumer: TriggerConsumer,
        *,
        spawn_prompt: PromptSpawner | None = None,
        require_prompt_root: bool = False,
    ) -> None:
        if kind is ScheduleKind.SCHEDULE:
            self._spawn_prompt = spawn_prompt
            self._require_prompt_root = require_prompt_root
        elif spawn_prompt is not None or require_prompt_root:
            raise ValueError("only scheduled prompts support background delivery")
        self._consumers[kind] = consumer

    def _unbound_prompt(self, schedule: ScheduleDefinition) -> bool:
        # 真实模型宿主不推进、认领或耗尽旧版未绑根的提示计划。空提示仍按原协议报错。
        return (
            self._require_prompt_root
            and schedule.kind is ScheduleKind.SCHEDULE
            and bool(schedule.payload.get("prompt"))
            and not schedule.execution_bound
        )

    def prompt_current(self, trigger: TriggerRecord) -> bool:
        return self._store.prompt_current(trigger)

    def guard_prompt_commit(self, trigger: TriggerRecord) -> AbstractContextManager[None]:
        return self._store.guard_prompt_commit(trigger)

    def bind_prompt_target(self, claim: TriggerRecord, target: str) -> TriggerRecord | None:
        if not self.prompt_running(claim):
            return None
        return self._store.bind_prompt_target(claim, target)

    def prompt_running(self, trigger: TriggerRecord) -> bool:
        return self._active_prompts.get(trigger.schedule_id or "") == trigger.id

    def _release_prompt(self, trigger: TriggerRecord) -> None:
        if self.prompt_running(trigger):
            self._active_prompts.pop(trigger.schedule_id or "", None)

    def get_consumer(self, kind: ScheduleKind) -> TriggerConsumer | None:
        """读取当前消费者，供组合根叠加统一任务入口而不丢掉既有消费者。"""
        return self._consumers.get(kind)

    def register_maintenance(self, maintenance: Callable[[], Awaitable[None]]) -> None:
        """登记每轮 tick 的旁路维护（当前只有统一通知中心使用）。"""
        self._maintenance = maintenance

    def register_event_consumer(
        self,
        consumer: TriggerConsumer,
        *,
        accepts: Callable[[TriggerRecord], bool] | None = None,
    ) -> None:
        """注册外部事件触发的下游消费者（与时间触发同一 `TriggerConsumer` 契约）。

        `accepts` 为可选的认领过滤：只对返回 True 的事件触发调用消费者；被拒绝认领的
        触发记录保持 `PENDING`（等同于没有消费者），不会被错误吞掉或标记终态。
        """
        self._event_consumer = consumer
        self._event_consumer_accepts = accepts

    def get_event_consumer(
        self,
    ) -> tuple[TriggerConsumer | None, Callable[[TriggerRecord], bool] | None]:
        """读取当前事件消费者与认领过滤，供组合根叠加而不丢掉既有消费者。"""
        return self._event_consumer, self._event_consumer_accepts

    # ------------------------------------------------------------ 生命周期

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        # 启动时加载持久化调度状态；损坏文件 fail-closed，由生命周期启动失败路径收尾。
        self._store.load()
        self._running = True
        self._task = start_poll(self._loop, task_name="reminder-scheduler")

    async def stop(self) -> None:
        self._running = False
        task = self._task
        self._task = None
        await stop_poll(task)

    async def _maintenance_tick(self) -> None:
        """每轮 tick 后读取最新维护钩子（start 之后仍可 register_maintenance）。"""
        if self._maintenance is not None:
            await self._maintenance()

    async def _loop(self) -> None:
        await poll_loop(
            running=lambda: self._running,
            tick=self.tick,
            clock=self._clock,
            interval_s=self._interval_s,
            task_name="reminder-scheduler",
            error_message="scheduler tick failed",
            maintenance=self._maintenance_tick,
            maintenance_error_message="scheduler maintenance tick failed",
        )

    # ------------------------------------------------------------ 调度定义操作

    def create_schedule(
        self,
        *,
        kind: ScheduleKind,
        timing: ScheduleTiming,
        timezone: str = "UTC",
        scope: str = "local",
        payload: dict[str, Any] | None = None,
        missed_policy: MissedPolicy = MissedPolicy.COALESCE,
        catch_up_limit: int = 3,
        missed_grace_seconds: float = 60.0,
        schedule_id: str | None = None,
        correlation_id: str | None = None,
        version: int = 1,
    ) -> ScheduleDefinition:
        moment = to_utc(self._clock.now())
        sid = schedule_id or f"sch_{uuid.UUID(int=secrets.randbits(128)).hex[:12]}"
        provisional = ScheduleDefinition(
            id=sid,
            kind=kind,
            scope=scope,
            timezone=timezone,
            timing=timing,
            status=ScheduleStatus.ACTIVE,
            next_fire_at=None,
            missed_policy=missed_policy,
            catch_up_limit=catch_up_limit,
            missed_grace_seconds=missed_grace_seconds,
            payload=dict(payload) if payload else {},
            version=version,
            created_at=moment,
            updated_at=moment,
            correlation_id=correlation_id,
        )
        next_fire = initial_next_fire(provisional, now=moment)
        definition = provisional.model_copy(update={"next_fire_at": next_fire})
        return self._store.add_schedule(definition)

    def get_schedule(self, schedule_id: str) -> ScheduleDefinition | None:
        return self._store.get_schedule(schedule_id)

    def list_schedules(
        self,
        *,
        kind: ScheduleKind | None = None,
        status: ScheduleStatus | None = None,
        include_cancelled: bool = True,
    ) -> list[ScheduleDefinition]:
        return self._store.list_schedules(
            kind=kind, status=status, include_cancelled=include_cancelled
        )

    def modify_schedule(
        self,
        schedule_id: str,
        *,
        timing: ScheduleTiming | None = None,
        timezone: str | None = None,
        payload: dict[str, Any] | None = None,
        missed_policy: MissedPolicy | None = None,
        catch_up_limit: int | None = None,
        missed_grace_seconds: float | None = None,
        scope: str | None = None,
    ) -> ScheduleDefinition:
        return self._store.modify_schedule(
            schedule_id,
            now=self._clock.now(),
            timing=timing,
            timezone=timezone,
            payload=payload,
            missed_policy=missed_policy,
            catch_up_limit=catch_up_limit,
            missed_grace_seconds=missed_grace_seconds,
            scope=scope,
        )

    def pause_schedule(
        self, schedule_id: str, *, expected_version: int | None = None
    ) -> ScheduleDefinition:
        return self._store.pause_schedule(
            schedule_id, now=self._clock.now(), expected_version=expected_version
        )

    def resume_schedule(
        self, schedule_id: str, *, expected_version: int | None = None
    ) -> ScheduleDefinition:
        return self._store.resume_schedule(
            schedule_id, now=self._clock.now(), expected_version=expected_version
        )

    def cancel_schedule(self, schedule_id: str, *, expected_version: int | None = None) -> bool:
        return self._store.cancel_schedule(
            schedule_id, now=self._clock.now(), expected_version=expected_version
        )

    # ------------------------------------------------------------ 触发记录操作

    def get_trigger(self, trigger_id: str) -> TriggerRecord | None:
        return self._store.get_trigger(trigger_id)

    def list_triggers(
        self,
        *,
        schedule_id: str | None = None,
        kind: ScheduleKind | None = None,
        status: TriggerStatus | None = None,
        origin: TriggerOrigin | None = None,
        rule_id: str | None = None,
    ) -> list[TriggerRecord]:
        return self._store.list_triggers(
            schedule_id=schedule_id,
            kind=kind,
            status=status,
            origin=origin,
            rule_id=rule_id,
        )

    def stale_triggers(self) -> list[TriggerRecord]:
        return self._store.stale_triggers()

    def confirm_trigger(self, trigger_id: str, *, detail: str | None = None) -> TriggerRecord:
        return self._store.confirm_trigger(trigger_id, now=self._clock.now(), detail=detail)

    def skip_trigger(self, trigger_id: str, *, detail: str | None = None) -> TriggerRecord:
        return self._store.skip_trigger(trigger_id, now=self._clock.now(), detail=detail)

    def cancel_trigger(self, trigger_id: str, *, detail: str | None = None) -> TriggerRecord:
        return self._store.cancel_trigger(trigger_id, now=self._clock.now(), detail=detail)

    def fail_trigger(self, trigger_id: str, *, detail: str | None = None) -> TriggerRecord:
        return self._store.fail_trigger(trigger_id, now=self._clock.now(), detail=detail)

    # ------------------------------------------------------------ 核心 tick

    async def tick(self) -> int:
        """跑一轮：恢复 → 到期推进 → 派发。返回本轮新持久化的触发记录数。"""
        async with self._tick_lock:
            now = self._clock.now()
            await asyncio.to_thread(self._store.load)
            await self._recover_pending(now)
            await asyncio.to_thread(self._store.settle_prompt_limits, now=now)
            created = await self._materialize_due(now)
            await self._dispatch_pending(now)
            return created

    async def _recover_pending(self, now: datetime) -> None:
        pending = await asyncio.to_thread(self._store.list_triggers, status=TriggerStatus.PENDING)
        recovered: set[str] = set()
        for trigger in pending:
            # 事件来源触发由事件服务按规则状态/版本恢复；调度器不拿它们核对调度定义。
            if trigger.origin is not TriggerOrigin.SCHEDULE:
                continue
            schedule_id = trigger.schedule_id
            if schedule_id is None:  # pragma: no cover - TriggerRecord 校验保证
                continue
            schedule = await asyncio.to_thread(self._store.get_schedule, schedule_id)
            if is_stale_schedule_trigger(schedule, trigger):
                if trigger.delivery_uncertain:
                    continue
                await self._resolve_async(
                    trigger.id,
                    TriggerStatus.CANCELLED,
                    now=now,
                    detail="stale_trigger",
                )
                continue
            if schedule is None:  # pragma: no cover - 定义缺失已被 stale 判定拦下
                continue
            if (
                self._unbound_prompt(schedule)
                or schedule.id in recovered
                or schedule.status is not ScheduleStatus.ACTIVE
                or schedule.next_fire_at is None
                or schedule.next_fire_at > trigger.scheduled_for
            ):
                continue
            # 崩溃边界：触发记录已写、调度状态未推进 → 用既有记录补完推进，
            # 不再生成新触发（dedupe_key 稳定，重启后同一实例仍是同一条记录）。
            # 推进到"本次已记录实例"之后，停机期间剩余到期窗口交给本轮
            # `_materialize_due` 按该定义的错过策略处理（有界，不重复已记录实例）。
            batch = [
                item
                for item in pending
                if item.schedule_id == schedule.id
                and item.schedule_version == trigger.schedule_version
                and item.scheduled_for >= schedule.next_fire_at
            ]
            latest = max(batch, key=lambda item: item.scheduled_for)
            latest_occurrence = latest.scheduled_for
            next_fire = next_future_after(
                schedule, occurrence=latest_occurrence, now=latest_occurrence
            )
            complete = schedule.timing.type is ScheduleType.ONE_SHOT
            await asyncio.to_thread(
                self._store.advance_schedule,
                schedule.id,
                expected=schedule,
                next_fire_at=next_fire,
                complete=complete,
                # 部分补偿批可能已有旧实例因保留上限被裁剪，用物化序号补足水位。
                fired_count=max(len(batch), latest.fire_count - schedule.fire_count),
                fired_at=max(item.fired_at for item in batch),
                last_trigger_id=latest.id,
                now=now,
            )
            recovered.add(schedule.id)

    async def _materialize_due(self, now: datetime) -> int:
        created_total = 0
        active = await asyncio.to_thread(self._store.list_schedules, status=ScheduleStatus.ACTIVE)
        for snapshot in active:
            if snapshot.next_fire_at is None or snapshot.next_fire_at > now:
                continue
            fresh = await asyncio.to_thread(self._store.get_schedule, snapshot.id)
            if (
                fresh is None
                or self._unbound_prompt(fresh)
                or fresh.status is not ScheduleStatus.ACTIVE
                or fresh.version != snapshot.version
            ):
                continue
            if fresh.next_fire_at is None or fresh.next_fire_at > now:
                continue
            plan = plan_due(fresh, now)
            occurrences = plan.occurrences
            limit = fresh.prompt_limit
            if limit is not None:
                occurrences = occurrences[: max(0, limit - fresh.fire_count)]
            if not occurrences:
                if plan.complete or plan.next_fire_at != fresh.next_fire_at:
                    await asyncio.to_thread(
                        self._store.advance_schedule,
                        fresh.id,
                        expected=fresh,
                        next_fire_at=plan.next_fire_at,
                        complete=plan.complete,
                        fired_count=0,
                        fired_at=None,
                        skipped=plan.skipped > 0 and not plan.occurrences,
                        now=now,
                    )
                continue
            base_fire_count = fresh.fire_count
            batch: list[TriggerRecord] = []
            for index, occurrence in enumerate(occurrences):
                record = build_trigger_record(
                    fresh,
                    scheduled_for=occurrence.scheduled_for,
                    fired_at=now,
                    reason=occurrence.reason,
                    fire_count=base_fire_count + index + 1,
                    missed_count=occurrence.missed_count,
                )
                try:
                    stored, created = await asyncio.to_thread(self._store.record_trigger, record)
                except ScheduleChanged:
                    break
                if created:
                    created_total += 1
                batch.append(stored)
            if len(batch) != len(occurrences):
                continue
            # 故障注入点：触发记录已落盘、调度状态尚未推进。
            if self._fault_hook is not None:
                self._fault_hook(batch[-1])
            await asyncio.to_thread(
                self._store.advance_schedule,
                fresh.id,
                expected=fresh,
                next_fire_at=plan.next_fire_at,
                complete=plan.complete,
                fired_count=len(batch),
                fired_at=now,
                last_trigger_id=batch[-1].id,
                now=now,
            )
        return created_total

    async def _dispatch_pending(self, now: datetime) -> None:
        pending = await asyncio.to_thread(self._store.list_triggers, status=TriggerStatus.PENDING)
        for trigger in pending:
            fresh_trigger = await asyncio.to_thread(self._store.get_trigger, trigger.id)
            if (
                fresh_trigger is None
                or fresh_trigger.status is not TriggerStatus.PENDING
                or fresh_trigger.delivery_uncertain
            ):
                continue
            if fresh_trigger.origin is TriggerOrigin.EVENT:
                # 事件触发的规则有效性由事件服务在规则变更/恢复时维护（取消旧版本待处理
                # 触发），这里只按契约派发；没有事件消费者时保持 PENDING。
                consumer = self._event_consumer
                if consumer is None:
                    continue
                accepts = self._event_consumer_accepts
                if accepts is not None:
                    try:
                        claimed = bool(accepts(fresh_trigger))
                    except Exception:
                        _LOGGER.exception("event consumer filter failed: %s", fresh_trigger.id)
                        claimed = False
                    if not claimed:
                        continue
                await self._run_consumer(consumer, fresh_trigger, now)
                continue
            schedule_id = fresh_trigger.schedule_id
            schedule = (
                await asyncio.to_thread(self._store.get_schedule, schedule_id)
                if schedule_id is not None
                else None
            )
            if is_stale_schedule_trigger(schedule, fresh_trigger):
                await self._resolve_async(
                    fresh_trigger.id,
                    TriggerStatus.CANCELLED,
                    now=now,
                    detail="stale_trigger",
                )
                continue
            kind = fresh_trigger.schedule_kind
            consumer = self._consumers.get(kind) if kind is not None else None
            if consumer is None:
                continue
            if fresh_trigger.is_prompt:
                if (
                    schedule is None
                    or self._unbound_prompt(schedule)
                    or not schedule_id
                    or schedule_id in self._active_prompts
                ):
                    continue
                prompt = await asyncio.to_thread(
                    self._store.claim_prompt, fresh_trigger, now=self._clock.now()
                )
                if prompt is None:
                    continue
                self._active_prompts[schedule_id] = prompt.id
                if self._spawn_prompt is None:
                    try:
                        await self._deliver_prompt(consumer, prompt)
                    finally:
                        self._release_prompt(prompt)
                else:
                    delivery = self._deliver_prompt(consumer, prompt)
                    try:
                        task = self._spawn_prompt(delivery)
                    except BaseException:
                        self._release_prompt(prompt)
                        delivery.close()
                        raise

                    # 首次调度前即被取消时，协程根本不会进入 try/finally。
                    def finished(_: asyncio.Task[None], item: TriggerRecord = prompt) -> None:
                        self._release_prompt(item)

                    task.add_done_callback(finished)
                continue
            await self._run_consumer(consumer, fresh_trigger, now)

    async def _deliver_prompt(self, consumer: TriggerConsumer, trigger: TriggerRecord) -> None:
        """耗时模型轮由 Runtime 持有、关停；本次实际结果而非入队成功才是终态。"""
        detail: str | None
        try:
            try:
                if not await asyncio.to_thread(self.prompt_current, trigger):
                    status, detail = TriggerStatus.CANCELLED, "stale_trigger"
                else:
                    status, detail = _normalize_outcome(await consumer(trigger))
            except asyncio.CancelledError:
                # 关停可能发生在操作之后；保留认领，不捏造终态或自动重投。
                raise
            except Exception as exc:
                self.last_error = f"scheduled prompt: {type(exc).__name__}"
                _LOGGER.error("prompt delivery failed: %s (%s)", trigger.id, type(exc).__name__)
                status, detail = TriggerStatus.FAILED, "delivery_unconfirmed"
            await asyncio.to_thread(
                self._store.transition_trigger,
                trigger.id,
                status,
                now=self._clock.now(),
                detail=detail,
                claim=trigger,
            )
            await asyncio.to_thread(self._store.settle_prompt_limits, now=self._clock.now())
        except Exception as exc:
            # 结算失败不以第二次投递补救。重启后以触发库中真正提交的记录为准。
            self.last_error = f"prompt receipt: {type(exc).__name__}"
            _LOGGER.error("cannot save prompt receipt: %s (%s)", trigger.id, type(exc).__name__)

    async def _run_consumer(
        self, consumer: TriggerConsumer, trigger: TriggerRecord, now: datetime
    ) -> None:
        try:
            outcome = await consumer(trigger)
            status, detail = _normalize_outcome(outcome)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            _LOGGER.exception("trigger consumer failed: %s", trigger.id)
            await self._resolve_async(
                trigger.id,
                TriggerStatus.FAILED,
                now=now,
                detail=f"{type(exc).__name__}: {exc}",
            )
            return
        await self._resolve_async(trigger.id, status, now=now, detail=detail)

    async def _resolve_async(
        self,
        trigger_id: str,
        status: TriggerStatus,
        *,
        now: datetime,
        detail: str | None,
    ) -> None:
        try:
            await asyncio.to_thread(
                self._store.transition_trigger,
                trigger_id,
                status,
                now=now,
                detail=detail,
            )
        except (KeyError, ValueError) as exc:
            _LOGGER.warning("cannot resolve trigger %s to %s: %s", trigger_id, status, exc)

    async def _dispatch_reminder(self, trigger: TriggerRecord) -> tuple[TriggerStatus, str]:
        schedule_id = trigger.schedule_id
        if schedule_id is None:  # pragma: no cover - REMINDER 触发必为调度来源
            return TriggerStatus.FAILED, "missing_schedule_id"
        schedule = await asyncio.to_thread(self._store.get_schedule, schedule_id)
        next_due: datetime | None = None
        if (
            schedule is not None
            and schedule.status is ScheduleStatus.ACTIVE
            and schedule.next_fire_at is not None
        ):
            next_due = schedule.next_fire_at
        raw_session = trigger.payload.get("session_id")
        session_id = (
            raw_session.strip() if isinstance(raw_session, str) and raw_session.strip() else None
        )
        notice = ReminderNotice(
            text=str(trigger.payload.get("text", "")),
            reminder_id=schedule_id,
            fire_count=max(1, trigger.fire_count),
            scheduled_for=trigger.scheduled_for,
            fired_at=trigger.fired_at,
            next_due_at=next_due,
            trigger_id=trigger.id,
            session_id=session_id,
        )
        try:
            await self._bus.emit(EVENT_NOTICE, notice)
        except Exception as exc:
            self.last_error = str(exc)
            _LOGGER.exception("failed to emit reminder notice: %s", trigger.schedule_id)
            return TriggerStatus.FAILED, f"emit_error: {exc}"
        self.fired_count += 1
        if self._bus.failures:
            self.last_error = self._bus.failures[-1].error.__class__.__name__
        return TriggerStatus.PROCESSED, "notice_emitted"


__all__ = [
    "POLL_INTERVAL_S",
    "TriggerConsumer",
    "TriggerOutcome",
    "UnifiedScheduler",
]
