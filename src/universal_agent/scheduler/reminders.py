"""主动提醒（兼容外壳）：旧提醒 API 委托统一调度存储与引擎。

TASK-03 起，提醒不再是独立的一套定时器：它只是统一调度体系里的
`ScheduleKind.REMINDER` 类别，与 `TASK` / `HEARTBEAT` 共用同一套调度定义、
时间计算、持久化触发记录与单循环引擎（`contracts.py` / `store.py` / `engine.py`）。

本模块保留旧的公开面（`Reminder` / `ReminderKind` / `ReminderNotice` /
`ReminderStore` / `ReminderScheduler` / `EVENT_NOTICE` / `POLL_INTERVAL_S`），
行为与升级前保持一致：

- 旧 `data_dir/reminders.json` 仍在原位置被读取（首次迁移到统一库）并被兼容投影
  写回，旧读取方/工具看到的状态不变；历史已完成的提醒迁移为 `COMPLETED`，
  **不会重发**。
- 一次性 / 周期语义不变：一次性触发后 `done=True`；周期按原定时刻推进，不漂移。
- 触发前先把触发记录与调度推进落盘，重启后不重复触发已完成的提醒。
- 通知仍然只发 `notice_bus` 的 `EVENT_NOTICE`（`agent/notice`），调度器不调用任何
  工具或模型；普通提醒不调用 LLM。
- 普通提醒仍不提供可靠投递保证（`emit` 后进程被杀可能丢通知）：触发记录标
  `PROCESSED` 只表示已派发到事件总线，可靠通知投递是 TASK-09 的范围。

`ReminderStore.mark_fired` / `due_now` 仍保留为存储层直调方法（测试/旧调用方
可用）；正常运行时由 `UnifiedScheduler` 推进。
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import Field

from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.clock import (
    Clock,
    SystemClock,
)
from universal_agent.model.types import StrictModel
from universal_agent.scheduler.contracts import (
    EVENT_NOTICE,
    MissedPolicy,
    ReminderNotice,
    ScheduleDefinition,
    ScheduleKind,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleType,
    TriggerRecord,
    to_utc,
)
from universal_agent.scheduler.engine import (
    POLL_INTERVAL_S,
    TriggerConsumer,
    UnifiedScheduler,
)
from universal_agent.scheduler.store import SchedulerStore

# 轮询间隔。取 1s 是"够快且开销可忽略"的折中：提醒的粒度是分钟，没人要求毫秒级。
# 注：常量定义在 engine.py，这里重导出保持旧导入路径可用。


class ReminderKind(StrEnum):
    ONCE = "once"
    # 周期提醒：interval 是重复间隔；到点后基于"原定触发时刻"推进，避免逐次漂移。
    RECURRING = "recurring"


class Reminder(StrictModel):
    id: str
    text: str
    kind: ReminderKind
    # 下一次应触发的时刻（UTC，带时区）。一次性提醒触发后 done=True。
    due_at: datetime
    created_at: datetime
    # 周期提醒的重复间隔；一次性提醒为 None。
    interval: timedelta | None = Field(default=None)
    done: bool = False
    last_fired_at: datetime | None = None
    # 触发次数。周期提醒每触发一次就 +1，用于观测"有没有重复"。
    fire_count: int = 0
    # 发起该提醒的会话 id（工具路径记录）；触发时用于给该会话写触发注记。
    session_id: str | None = None

    def to_json(self) -> dict[str, Any]:
        data = self.model_dump(mode="json")
        # timedelta 在 JSON 里存成秒数，读回时还原。
        if self.interval is not None:
            data["interval"] = self.interval.total_seconds()
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Reminder:
        raw = dict(data)
        interval = raw.get("interval")
        if isinstance(interval, (int, float)):
            raw["interval"] = timedelta(seconds=float(interval))
        return cls.model_validate(raw)


def _to_reminder(schedule: ScheduleDefinition) -> Reminder:
    """把一条 REMINDER 调度定义投影回旧 `Reminder` 模型（兼容视图）。"""
    timing = schedule.timing
    due_at = schedule.next_fire_at
    if due_at is None:
        due_at = timing.run_at or timing.first_fire_at or schedule.created_at
    interval: timedelta | None = None
    if timing.type is ScheduleType.FIXED_INTERVAL and timing.interval_seconds is not None:
        interval = timedelta(seconds=timing.interval_seconds)
    raw_session = schedule.payload.get("session_id")
    session_id = raw_session if isinstance(raw_session, str) and raw_session else None
    return Reminder(
        id=schedule.id,
        text=str(schedule.payload.get("text", "")),
        kind=(
            ReminderKind.ONCE if timing.type is ScheduleType.ONE_SHOT else ReminderKind.RECURRING
        ),
        due_at=due_at,
        created_at=schedule.created_at,
        interval=interval,
        done=schedule.status is ScheduleStatus.COMPLETED,
        last_fired_at=schedule.last_fired_at,
        fire_count=schedule.fire_count,
        session_id=session_id,
    )


class ReminderStore:
    """提醒的兼容存储：写读统一 `SchedulerStore`，对外仍是旧 `Reminder` API。"""

    def __init__(
        self,
        path: Path,
        *,
        clock: Clock | None = None,
        max_history: int = 1000,
        max_pending_per_schedule: int = 200,
    ) -> None:
        self.path = path
        self._clock = clock or SystemClock()
        scheduler_dir = path.parent / "scheduler"
        self._scheduler = SchedulerStore(
            schedules_path=scheduler_dir / "schedules.json",
            triggers_path=scheduler_dir / "triggers.json",
            legacy_reminders_path=path,
            clock=self._clock,
            max_history=max_history,
            max_pending_per_schedule=max_pending_per_schedule,
        )

    @property
    def scheduler_store(self) -> SchedulerStore:
        """底层统一调度存储（高级接入 / 测试观测用）。"""
        return self._scheduler

    @property
    def load_errors(self) -> tuple[str, ...]:
        return self._scheduler.load_errors

    # —— 加载 / 保存 ——

    def load(self) -> None:
        """首次访问时读取；损坏则拒绝启动（fail-closed）。"""
        self._scheduler.load()

    @staticmethod
    def _new_id() -> str:
        return f"rem_{uuid.UUID(int=secrets.randbits(128)).hex[:12]}"

    # —— CRUD（同步；调用方用 asyncio.to_thread 包一层以免阻塞事件循环）——

    def create(
        self,
        text: str,
        *,
        due_at: datetime,
        kind: ReminderKind = ReminderKind.ONCE,
        interval: timedelta | None = None,
        session_id: str | None = None,
    ) -> Reminder:
        self.load()
        if not text.strip():
            raise ValueError("reminder text must not be empty")
        if kind is ReminderKind.RECURRING and (interval is None or interval.total_seconds() <= 0):
            raise ValueError("recurring reminder requires a positive interval")
        due_utc = to_utc(due_at)
        owner = session_id.strip() if isinstance(session_id, str) and session_id.strip() else None
        if kind is ReminderKind.ONCE:
            timing = ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=due_utc)
        else:
            assert interval is not None
            timing = ScheduleTiming(
                type=ScheduleType.FIXED_INTERVAL,
                first_fire_at=due_utc,
                interval_seconds=interval.total_seconds(),
            )
        now = to_utc(self._clock.now())
        payload: dict[str, Any] = {"text": text.strip()}
        if owner is not None:
            # 只存会话 id 这一个附加字段：不存整段上下文，触发时不依赖会话仍然打开。
            payload["session_id"] = owner
        schedule = ScheduleDefinition(
            id=self._new_id(),
            kind=ScheduleKind.REMINDER,
            scope="local",
            timezone="UTC",
            timing=timing,
            status=ScheduleStatus.ACTIVE,
            next_fire_at=due_utc,
            missed_policy=MissedPolicy.COALESCE,
            payload=payload,
            version=1,
            created_at=now,
            updated_at=now,
        )
        stored = self._scheduler.add_schedule(schedule)
        return _to_reminder(stored)

    def get(self, reminder_id: str) -> Reminder | None:
        self.load()
        schedule = self._scheduler.get_schedule(reminder_id)
        if (
            schedule is None
            or schedule.kind is not ScheduleKind.REMINDER
            or schedule.status is ScheduleStatus.CANCELLED
        ):
            return None
        return _to_reminder(schedule)

    def all(self, *, include_done: bool = False) -> list[Reminder]:
        self.load()
        items = [
            _to_reminder(schedule)
            for schedule in self._scheduler.list_schedules(kind=ScheduleKind.REMINDER)
            if schedule.status is not ScheduleStatus.CANCELLED
        ]
        if not include_done:
            items = [r for r in items if not r.done]
        items.sort(key=lambda r: r.due_at)
        return items

    def cancel(self, reminder_id: str) -> bool:
        """取消提醒（对外语义仍是删除/不再出现）。返回是否真的取消了。"""
        self.load()
        schedule = self._scheduler.get_schedule(reminder_id)
        if (
            schedule is None
            or schedule.kind is not ScheduleKind.REMINDER
            or schedule.status is ScheduleStatus.CANCELLED
        ):
            return False
        return self._scheduler.cancel_schedule(reminder_id, now=self._clock.now())

    def update(
        self,
        reminder_id: str,
        *,
        text: str | None = None,
        due_at: datetime | None = None,
    ) -> Reminder:
        self.load()
        schedule = self._scheduler.get_schedule(reminder_id)
        if (
            schedule is None
            or schedule.kind is not ScheduleKind.REMINDER
            or schedule.status is ScheduleStatus.CANCELLED
        ):
            raise KeyError(reminder_id)
        changes: dict[str, Any] = {}
        if text is not None:
            if not text.strip():
                raise ValueError("reminder text must not be empty")
            payload = dict(schedule.payload)
            payload["text"] = text.strip()
            changes["payload"] = payload
        if due_at is not None:
            due_utc = to_utc(due_at)
            if schedule.timing.type is ScheduleType.ONE_SHOT:
                new_timing = ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=due_utc)
            else:
                assert schedule.timing.interval_seconds is not None
                new_timing = ScheduleTiming(
                    type=ScheduleType.FIXED_INTERVAL,
                    first_fire_at=due_utc,
                    interval_seconds=schedule.timing.interval_seconds,
                )
            changes["timing"] = new_timing
            changes["next_fire_at"] = due_utc
            # 改时间后视为重新排程：清掉完成标记与触发计数，允许它再次触发。
            changes["status"] = ScheduleStatus.ACTIVE
            changes["last_fired_at"] = None
            changes["fire_count"] = 0
        if not changes:
            return _to_reminder(schedule)
        now = to_utc(self._clock.now())
        changes["version"] = schedule.version + 1
        changes["updated_at"] = now
        updated = schedule.model_copy(update=changes)
        self._scheduler.put_schedule(
            updated,
            cancel_pending_detail="schedule_modified",
            now=now,
        )
        return _to_reminder(updated)

    # —— 触发（由调度器调用）——

    def mark_fired(self, reminder_id: str, *, fired_at: datetime) -> Reminder | None:
        """存储层直调：标记一次触发（一次性完成；周期推进到下一次）。"""
        self.load()
        schedule = self._scheduler.get_schedule(reminder_id)
        if schedule is None or schedule.kind is not ScheduleKind.REMINDER:
            return None
        moment = to_utc(fired_at)
        if schedule.timing.type is ScheduleType.ONE_SHOT:
            updated = self._scheduler.advance_schedule(
                reminder_id,
                next_fire_at=None,
                complete=True,
                fired_count=1,
                fired_at=moment,
                now=moment,
            )
            return _to_reminder(updated)
        interval = schedule.timing.interval_seconds
        assert interval is not None
        next_due = schedule.next_fire_at or schedule.timing.first_fire_at or moment
        # 基于"原定时刻"推进而非 fired_at：即使轮询晚了几秒，下次也不会越推越晚。
        while next_due <= moment:
            next_due += timedelta(seconds=interval)
        updated = self._scheduler.advance_schedule(
            reminder_id,
            next_fire_at=next_due,
            complete=False,
            fired_count=1,
            fired_at=moment,
            now=moment,
        )
        return _to_reminder(updated)

    def due_now(self, *, now: datetime) -> list[Reminder]:
        self.load()
        moment = to_utc(now)
        items = [
            _to_reminder(schedule)
            for schedule in self._scheduler.list_schedules(
                kind=ScheduleKind.REMINDER, status=ScheduleStatus.ACTIVE
            )
            if schedule.next_fire_at is not None and schedule.next_fire_at <= moment
        ]
        items.sort(key=lambda r: r.due_at)
        return items


class ReminderScheduler:
    """提醒调度（兼容外壳）：后台轮询委托统一 `UnifiedScheduler`。

    - 单进程 asyncio 任务；`start()` 幂等，`stop()` 可重复调用。
    - 到点只把提醒内容作为 `agent/notice` 发到事件总线，不调用任何工具/模型。
    - 通知失败（emit 的 handler 抛错）由总线 `failures` 记录并反映到 `last_error`。
    """

    def __init__(
        self,
        store: ReminderStore,
        bus: TypedEventBus,
        *,
        clock: Clock | None = None,
        interval_s: float = POLL_INTERVAL_S,
    ) -> None:
        self._store = store
        self._engine = UnifiedScheduler(
            store.scheduler_store,
            bus,
            clock=clock or SystemClock(),
            interval_s=interval_s,
        )

    @property
    def store(self) -> ReminderStore:
        return self._store

    @property
    def scheduler(self) -> UnifiedScheduler:
        """底层统一调度引擎（TASK / HEARTBEAT 接入与观测用）。"""
        return self._engine

    @property
    def last_error(self) -> str | None:
        return self._engine.last_error

    @property
    def fired_count(self) -> int:
        return self._engine.fired_count

    @property
    def _task(self) -> Any:
        return self._engine._task

    @property
    def _running(self) -> bool:
        return self._engine._running

    def register_consumer(self, kind: ScheduleKind, consumer: TriggerConsumer) -> None:
        self._engine.register_consumer(kind, consumer)

    def start(self) -> None:
        self._engine.start()

    async def stop(self) -> None:
        await self._engine.stop()

    async def tick(self) -> int:
        """跑一次到期检查，返回本次新触发（落盘）了多少条。"""
        return await self._engine.tick()

    def list_triggers(
        self,
        *,
        schedule_id: str | None = None,
        kind: ScheduleKind | None = None,
    ) -> list[TriggerRecord]:
        return self._engine.list_triggers(schedule_id=schedule_id, kind=kind)


__all__ = [
    "EVENT_NOTICE",
    "POLL_INTERVAL_S",
    "Reminder",
    "ReminderKind",
    "ReminderNotice",
    "ReminderScheduler",
    "ReminderStore",
]
