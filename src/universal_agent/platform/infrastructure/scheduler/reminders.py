"""主动提醒：持久化 + 到点触发。

设计边界（与项目其他部分一致）：

- **调度不进 Agent Core**：这里是 platform/infrastructure 层的独立服务，Agent 只通过
  `ToolExecutor` 的工具间接访问它，循环本身完全不知道提醒的存在。
- **不建第二个 Agent**：到点后只做一件事——往现有事件总线发 `agent/notice`。
  通知是"给人看的一句话"，不是模型说的话，因此不落进会话事实层、不污染上下文。
- **持久化是唯一事实**：提醒写在 `data_dir/reminders.json`（原子替换写），进程重启后
  重建。完成的时刻写进同一个文件，因此"重启后重复通知"在数据结构上就不可能。

安全：触发通知**不调用任何工具**，因此不存在"定时器绕过权限执行付款/删文件"的路径。
提醒文本里若要求做敏感动作，仍必须由用户在对话里发起、走正常 ToolExecutor 审批。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import uuid
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import Field

from universal_agent.agent.intelligence.contracts.types import StrictModel
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.clock import Clock, SystemClock
from universal_agent.agent.kernel.types.clock import sleep as clock_sleep

_LOGGER = logging.getLogger(__name__)

# 事件名与 notice 载荷刻意**不 import agent/runtime**：那条依赖是逆流边（RANK 6），
# 分层守门会红。提醒的载荷就是"一句话 + 来源"，自己定义一个同样形状的模型即可；
# 事件名与前端约定一致，SSE 转发 model_dump 后与 runtime 的 NoticeRaised 完全同形。
EVENT_NOTICE = "agent/notice"


class ReminderNotice(StrictModel):
    text: str
    source: str = "reminder"


# 轮询间隔。取 1s 是"够快且开销可忽略"的折中：提醒的粒度是分钟，没人要求毫秒级。
POLL_INTERVAL_S = 1.0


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


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


class ReminderStore:
    """提醒的持久化存储。所有写操作同步落盘（数据量小，调用方在 to_thread 里跑）。"""

    def __init__(self, path: Path, *, clock: Clock | None = None) -> None:
        self.path = path
        self._clock = clock or SystemClock()
        self._reminders: dict[str, Reminder] = {}
        self._loaded = False

    # —— 加载 / 保存 ——

    def load(self) -> None:
        """首次访问时读取；文件不存在 = 空。损坏则拒绝启动（fail-closed）。"""
        if self._loaded:
            return
        self._loaded = True
        if not self.path.exists():
            return
        raw = json.loads(self.path.read_text(encoding="utf-8") or "[]")
        if not isinstance(raw, list):
            raise ValueError(f"reminders file must be a JSON array: {self.path}")
        for item in raw:
            reminder = Reminder.model_validate(item)
            self._reminders[reminder.id] = reminder

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = [r.model_dump(mode="json") for r in self._reminders.values()]
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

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
    ) -> Reminder:
        self.load()
        if not text.strip():
            raise ValueError("reminder text must not be empty")
        if kind is ReminderKind.RECURRING and (interval is None or interval.total_seconds() <= 0):
            raise ValueError("recurring reminder requires a positive interval")
        reminder = Reminder(
            id=self._new_id(),
            text=text.strip(),
            kind=kind,
            due_at=due_at,
            interval=interval,
            created_at=self._clock.now(),
        )
        self._reminders[reminder.id] = reminder
        self._save()
        return reminder

    def get(self, reminder_id: str) -> Reminder | None:
        self.load()
        return self._reminders.get(reminder_id)

    def all(self, *, include_done: bool = False) -> list[Reminder]:
        self.load()
        items = sorted(self._reminders.values(), key=lambda r: r.due_at)
        return items if include_done else [r for r in items if not r.done]

    def cancel(self, reminder_id: str) -> bool:
        """删除提醒（取消）。返回是否真的删掉了。"""
        self.load()
        if reminder_id not in self._reminders:
            return False
        del self._reminders[reminder_id]
        self._save()
        return True

    def update(
        self,
        reminder_id: str,
        *,
        text: str | None = None,
        due_at: datetime | None = None,
    ) -> Reminder:
        self.load()
        reminder = self._reminders.get(reminder_id)
        if reminder is None:
            raise KeyError(reminder_id)
        changes: dict[str, Any] = {}
        if text is not None:
            if not text.strip():
                raise ValueError("reminder text must not be empty")
            changes["text"] = text.strip()
        if due_at is not None:
            changes["due_at"] = due_at
            # 改时间后视为重新排程：清掉完成标记与触发计数，允许它再次触发。
            changes["done"] = False
            changes["last_fired_at"] = None
            changes["fire_count"] = 0
        reminder = reminder.model_copy(update=changes)
        self._reminders[reminder_id] = reminder
        self._save()
        return reminder

    # —— 触发（由调度器调用）——

    def mark_fired(self, reminder_id: str, *, fired_at: datetime) -> Reminder | None:
        """标记一次触发：一次性标记完成；周期推进到下一次。返回更新后的提醒。"""
        self.load()
        reminder = self._reminders.get(reminder_id)
        if reminder is None:
            return None
        changes: dict[str, Any] = {
            "last_fired_at": fired_at,
            "fire_count": reminder.fire_count + 1,
        }
        if reminder.kind is ReminderKind.ONCE:
            changes["done"] = True
        elif reminder.interval is not None:
            # 基于"原定时刻"推进而非 fired_at：即使轮询晚了几秒，下次也不会越推越晚。
            next_due = reminder.due_at
            now = fired_at
            while next_due <= now:
                next_due += reminder.interval
            changes["due_at"] = next_due
        reminder = reminder.model_copy(update=changes)
        self._reminders[reminder_id] = reminder
        self._save()
        return reminder

    def due_now(self, *, now: datetime) -> list[Reminder]:
        self.load()
        return [
            r
            for r in self._reminders.values()
            if not r.done and r.due_at <= now
        ]


class ReminderScheduler:
    """后台轮询调度器：到点把提醒内容作为 notice 发到事件总线。

    - 单进程 asyncio 任务；`start()` 幂等，`stop()` 可重复调用。
    - 每个提醒在同一轮里只触发一次；触发状态立即落盘，崩溃重启也不会重发已完成的。
    - 通知失败（emit 的 handler 抛错）由总线的 `failures` 记录，不假装成功：
      `last_error` 保留最后一次失败，供工具/测试观测。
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
        self._bus = bus
        self._clock = clock or SystemClock()
        self._interval_s = interval_s
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self.last_error: str | None = None
        self.fired_count = 0

    @property
    def store(self) -> ReminderStore:
        return self._store

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="reminder-scheduler")

    async def stop(self) -> None:
        self._running = False
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def tick(self) -> int:
        """跑一次到期检查，返回本次触发了多少条。测试可直接调用，不依赖轮询。"""
        now = self._clock.now()
        due = await asyncio.to_thread(self._store.due_now, now=now)
        fired = 0
        for reminder in due:
            # 先落"已触发"再通知：通知失败也不会让同一条在下一轮重复触发。
            updated = await asyncio.to_thread(
                self._store.mark_fired, reminder.id, fired_at=now
            )
            if updated is None:
                continue  # 已被别处取消
            try:
                await self._bus.emit(
                    EVENT_NOTICE,
                    ReminderNotice(text=updated.text, source="reminder"),
                )
            except Exception as exc:  # emit 本身隔离 handler 异常，这里防的是极端情况
                self.last_error = str(exc)
                _LOGGER.exception("failed to emit reminder notice: %s", reminder.id)
                continue
            fired += 1
            self.fired_count += 1
            # emit 是隔离派发：handler 失败会被记进 bus.failures，但不会抛到这里。
            # 为了"通知失败不假装成功"，把总线失败也反映出来。
            if self._bus.failures:
                self.last_error = self._bus.failures[-1].error.__class__.__name__
        return fired

    async def _loop(self) -> None:
        while self._running:
            try:
                await self.tick()
            except Exception:
                _LOGGER.exception("reminder scheduler tick failed")
            await clock_sleep(self._clock, self._interval_s)


__all__ = [
    "EVENT_NOTICE",
    "POLL_INTERVAL_S",
    "Reminder",
    "ReminderKind",
    "ReminderNotice",
    "ReminderScheduler",
    "ReminderStore",
]
