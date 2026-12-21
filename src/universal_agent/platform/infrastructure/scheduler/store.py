"""统一调度持久化：调度定义、持久化触发记录、旧提醒迁移与兼容投影。

存储布局（`data_dir/scheduler/`）：

- `schedules.json`：调度定义数组（三类对象同库存放，单一真相）。
- `triggers.json`：触发实例持久化记录数组。

旧 `data_dir/reminders.json` 兼容公式：
- **迁移读取**：首次启动（统一调度文件不存在）时读取旧提醒数组，转换为
  `ScheduleDefinition(kind=REMINDER)`。已完成的旧提醒转为 `COMPLETED`，**不创建**
  任何触发记录——历史提醒不会因为升级而被重发；未完成且到期的提醒保留原 due_at，
  由正常调度按错过策略处理；旧 id 原样保留。
- **兼容投影**：每次调度定义写盘后，把仍存在（非取消）的 REMINDER 定义按旧格式
  写回 `reminders.json`，让旧读取方/测试仍能看到 done/fire_count/text 等状态。
  统一库存才是权威，投影只是兼容视图。

一致性核心：触发实例记录先独立原子落盘（`record_trigger`），再推进调度状态
（`advance_schedule`）。两步之间崩溃时，重启后触发记录仍在（`PENDING`），调度状态
停在原计划时刻；引擎恢复阶段会用同一 `dedupe_key` 识别已记录实例并补完推进，不会
重复生成触发记录。

损坏/非法记录处理（fail-closed）：
- 文件顶层不是合法 JSON / 不是数组 → 抛 `SchedulerStateError` 拒绝启动。
- 单条记录 schema 非法（未知字段、时区非法、无时区时间等）→ 跳过并记入
  `load_errors` 与错误日志；不会进入内存状态，也就不会被执行。
"""

from __future__ import annotations

import copy
import json
import logging
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, TypeAdapter, ValidationError, field_validator, model_validator

from universal_agent.agent.intelligence.contracts.types import StrictModel
from universal_agent.kernel.clock import (
    Clock,
    SystemClock,
)
from universal_agent.platform.infrastructure.scheduler.contracts import (
    TERMINAL_TRIGGER_STATUSES,
    MissedPolicy,
    ScheduleDefinition,
    ScheduleKind,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleType,
    TriggerOrigin,
    TriggerRecord,
    TriggerStatus,
    initial_next_fire,
    resolve_timezone,
    to_utc,
)

_LOGGER = logging.getLogger(__name__)

_TIMEDELTA_ADAPTER: TypeAdapter[timedelta] = TypeAdapter(timedelta)


class SchedulerStateError(ValueError):
    """持久化调度状态损坏/不可解析（fail-closed）。"""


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


def _utc_checked(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return to_utc(value)


class _LegacyReminder(StrictModel):
    """旧 reminders.json 单条记录的解析模型（只用于迁移读取与兼容输出）。"""

    id: str = Field(min_length=1)
    text: str
    kind: Literal["once", "recurring"]
    due_at: datetime
    created_at: datetime
    interval: timedelta | None = None
    done: bool = False
    last_fired_at: datetime | None = None
    fire_count: int = Field(default=0, ge=0)

    @field_validator("due_at", "created_at", "last_fired_at", mode="after")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        return _utc_checked(value)

    @field_validator("interval", mode="before")
    @classmethod
    def _parse_interval(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, timedelta):
            return value
        if isinstance(value, bool):
            raise ValueError("interval must be seconds or ISO duration, not bool")
        if isinstance(value, (int, float)):
            if value <= 0:
                raise ValueError("interval must be positive")
            return timedelta(seconds=float(value))
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return None
            try:
                seconds = float(raw)
            except ValueError:
                try:
                    return _TIMEDELTA_ADAPTER.validate_python(raw)
                except ValidationError as exc:
                    raise ValueError(f"invalid interval: {value!r}") from exc
            if seconds <= 0:
                raise ValueError("interval must be positive")
            return timedelta(seconds=seconds)
        raise ValueError(f"invalid interval: {value!r}")

    @model_validator(mode="after")
    def _validate_recurring(self) -> _LegacyReminder:
        if self.kind == "recurring" and (
            self.interval is None or self.interval.total_seconds() <= 0
        ):
            raise ValueError("legacy recurring reminder requires positive interval")
        return self


class SchedulerStore:
    """持久化调度定义与触发记录（同步、线程安全；调用方可放 `asyncio.to_thread`）。"""

    def __init__(
        self,
        schedules_path: Path,
        triggers_path: Path,
        *,
        legacy_reminders_path: Path | None = None,
        clock: Clock | None = None,
        max_history: int = 1000,
        max_pending_per_schedule: int = 200,
    ) -> None:
        if max_history < 1:
            raise ValueError("max_history must be >= 1")
        if max_pending_per_schedule < 1:
            raise ValueError("max_pending_per_schedule must be >= 1")
        self.schedules_path = schedules_path
        self.triggers_path = triggers_path
        self.legacy_reminders_path = legacy_reminders_path
        self.max_history = max_history
        self.max_pending_per_schedule = max_pending_per_schedule
        self._clock = clock or SystemClock()
        self._lock = threading.RLock()
        self._loaded = False
        self._schedules: dict[str, ScheduleDefinition] = {}
        self._triggers: dict[str, TriggerRecord] = {}
        self._dedupe: dict[str, str] = {}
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
            if self.schedules_path.exists():
                raw = self._read_json_array(self.schedules_path, label="schedules")
                for index, item in enumerate(raw):
                    try:
                        schedule = ScheduleDefinition.model_validate(item)
                    except ValidationError as exc:
                        self._record_load_error(f"{self.schedules_path.name}[{index}]: {exc}")
                        continue
                    if schedule.id in self._schedules:
                        self._record_load_error(
                            f"{self.schedules_path.name}[{index}]: duplicate schedule id "
                            f"{schedule.id!r} ignored"
                        )
                        continue
                    self._schedules[schedule.id] = schedule
            elif self.legacy_reminders_path is not None and self.legacy_reminders_path.exists():
                self._migrate_legacy_unlocked()
            if self.triggers_path.exists():
                raw = self._read_json_array(self.triggers_path, label="triggers")
                for index, item in enumerate(raw):
                    try:
                        trigger = TriggerRecord.model_validate(item)
                    except ValidationError as exc:
                        self._record_load_error(f"{self.triggers_path.name}[{index}]: {exc}")
                        continue
                    if trigger.id in self._triggers:
                        self._record_load_error(
                            f"{self.triggers_path.name}[{index}]: duplicate trigger id "
                            f"{trigger.id!r} ignored"
                        )
                        continue
                    self._triggers[trigger.id] = trigger
                    self._dedupe[trigger.dedupe_key] = trigger.id
            self._loaded = True

    def _record_load_error(self, message: str) -> None:
        self._load_errors.append(message)
        _LOGGER.error("invalid persisted scheduler record skipped: %s", message)

    def _read_json_array(self, path: Path, *, label: str) -> list[Any]:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SchedulerStateError(f"cannot read {label} file {path}: {exc}") from exc
        if not text.strip():
            return []
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SchedulerStateError(f"{label} file is not valid JSON: {path}") from exc
        if not isinstance(raw, list):
            raise SchedulerStateError(f"{label} file must be a JSON array: {path}")
        return raw

    def _migrate_legacy_unlocked(self) -> None:
        legacy_path = self.legacy_reminders_path
        assert legacy_path is not None
        raw = self._read_json_array(legacy_path, label="legacy reminders")
        migrated = 0
        for index, item in enumerate(raw):
            try:
                old = _LegacyReminder.model_validate(item)
            except ValidationError as exc:
                self._record_load_error(f"{legacy_path.name}[{index}]: {exc}")
                continue
            if old.id in self._schedules:
                self._record_load_error(
                    f"{legacy_path.name}[{index}]: duplicate schedule id {old.id!r} ignored"
                )
                continue
            if old.kind == "once":
                timing = ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=old.due_at)
            else:
                assert old.interval is not None
                timing = ScheduleTiming(
                    type=ScheduleType.FIXED_INTERVAL,
                    first_fire_at=old.due_at,
                    interval_seconds=old.interval.total_seconds(),
                )
            # 已完成的历史提醒只转成 COMPLETED 定义：不产生触发记录，不会重发。
            status = ScheduleStatus.COMPLETED if old.done else ScheduleStatus.ACTIVE
            migrated_schedule = ScheduleDefinition(
                id=old.id,
                kind=ScheduleKind.REMINDER,
                scope="local",
                timezone="UTC",
                timing=timing,
                status=status,
                next_fire_at=None if old.done else old.due_at,
                missed_policy=MissedPolicy.COALESCE,
                payload={"text": old.text},
                version=1,
                fire_count=old.fire_count,
                last_fired_at=old.last_fired_at,
                created_at=old.created_at,
                updated_at=old.created_at,
            )
            self._schedules[migrated_schedule.id] = migrated_schedule
            migrated += 1
        if migrated or self._schedules:
            # 迁移只写统一库；旧文件原样保留，直到后续状态变化时更新兼容投影。
            self._write_schedules_unlocked(project_legacy=False)

    def _write_schedules_unlocked(self, *, project_legacy: bool = True) -> None:
        payload = [schedule.model_dump(mode="json") for schedule in self._schedules.values()]
        _atomic_write_text(
            self.schedules_path,
            json.dumps(payload, ensure_ascii=False, indent=2),
        )
        if project_legacy:
            self._write_legacy_projection_unlocked()

    def _write_triggers_unlocked(self) -> None:
        payload = [trigger.model_dump(mode="json") for trigger in self._triggers.values()]
        _atomic_write_text(
            self.triggers_path,
            json.dumps(payload, ensure_ascii=False, indent=2),
        )

    def _write_legacy_projection_unlocked(self) -> None:
        path = self.legacy_reminders_path
        if path is None:
            return
        items = [
            legacy_reminder_fields(schedule)
            for schedule in self._schedules.values()
            if schedule.kind is ScheduleKind.REMINDER
            and schedule.status is not ScheduleStatus.CANCELLED
        ]
        if not items and not path.exists():
            return
        _atomic_write_text(path, json.dumps(items, ensure_ascii=False, indent=2))

    # ------------------------------------------------------------ 调度定义 CRUD

    def get_schedule(self, schedule_id: str) -> ScheduleDefinition | None:
        with self._lock:
            self.load()
            return self._schedules.get(schedule_id)

    def list_schedules(
        self,
        *,
        kind: ScheduleKind | None = None,
        status: ScheduleStatus | None = None,
        include_cancelled: bool = True,
    ) -> list[ScheduleDefinition]:
        with self._lock:
            self.load()
            items: list[ScheduleDefinition] = []
            for schedule in self._schedules.values():
                if kind is not None and schedule.kind is not kind:
                    continue
                if status is not None and schedule.status is not status:
                    continue
                if not include_cancelled and schedule.status is ScheduleStatus.CANCELLED:
                    continue
                items.append(schedule)
            items.sort(
                key=lambda s: (
                    s.next_fire_at is None,
                    s.next_fire_at or s.created_at,
                    s.id,
                )
            )
            return items

    def add_schedule(self, schedule: ScheduleDefinition) -> ScheduleDefinition:
        with self._lock:
            self.load()
            if schedule.id in self._schedules:
                raise ValueError(f"schedule {schedule.id!r} already exists")
            self._schedules[schedule.id] = schedule
            self._write_schedules_unlocked()
            return schedule

    def put_schedule(
        self,
        schedule: ScheduleDefinition,
        *,
        cancel_pending_detail: str | None = None,
        now: datetime | None = None,
    ) -> ScheduleDefinition:
        with self._lock:
            self.load()
            self._schedules[schedule.id] = schedule
            self._write_schedules_unlocked()
            if cancel_pending_detail is not None:
                moment = to_utc(now or self._clock.now())
                cancelled = self._cancel_pending_for_schedule_unlocked(
                    schedule.id, moment, cancel_pending_detail
                )
                if cancelled:
                    self._write_triggers_unlocked()
            return schedule

    def advance_schedule(
        self,
        schedule_id: str,
        *,
        next_fire_at: datetime | None,
        complete: bool,
        fired_count: int,
        fired_at: datetime | None,
        now: datetime,
    ) -> ScheduleDefinition:
        with self._lock:
            self.load()
            schedule = self._schedules.get(schedule_id)
            if schedule is None:
                raise KeyError(schedule_id)
            changes: dict[str, Any] = {
                "next_fire_at": None if next_fire_at is None else to_utc(next_fire_at),
                "updated_at": to_utc(now),
            }
            if complete:
                changes["status"] = ScheduleStatus.COMPLETED
            if fired_count > 0:
                changes["fire_count"] = schedule.fire_count + fired_count
                if fired_at is not None:
                    changes["last_fired_at"] = to_utc(fired_at)
            updated = schedule.model_copy(update=changes)
            self._schedules[schedule_id] = updated
            self._write_schedules_unlocked()
            return updated

    def pause_schedule(self, schedule_id: str, *, now: datetime) -> ScheduleDefinition:
        with self._lock:
            self.load()
            schedule = self._schedules.get(schedule_id)
            if schedule is None:
                raise KeyError(schedule_id)
            if schedule.status in (ScheduleStatus.CANCELLED, ScheduleStatus.COMPLETED):
                raise ValueError(f"cannot pause schedule in status {schedule.status}")
            if schedule.status is ScheduleStatus.PAUSED:
                return schedule
            moment = to_utc(now)
            updated = schedule.model_copy(
                update={
                    "status": ScheduleStatus.PAUSED,
                    "version": schedule.version + 1,
                    "updated_at": moment,
                }
            )
            self._schedules[schedule_id] = updated
            self._write_schedules_unlocked()
            if self._cancel_pending_for_schedule_unlocked(schedule_id, moment, "schedule_paused"):
                self._write_triggers_unlocked()
            return updated

    def resume_schedule(self, schedule_id: str, *, now: datetime) -> ScheduleDefinition:
        with self._lock:
            self.load()
            schedule = self._schedules.get(schedule_id)
            if schedule is None:
                raise KeyError(schedule_id)
            if schedule.status in (ScheduleStatus.CANCELLED, ScheduleStatus.COMPLETED):
                raise ValueError(f"cannot resume schedule in status {schedule.status}")
            if schedule.status is ScheduleStatus.ACTIVE:
                return schedule
            moment = to_utc(now)
            updated = schedule.model_copy(
                update={
                    "status": ScheduleStatus.ACTIVE,
                    "version": schedule.version + 1,
                    "updated_at": moment,
                }
            )
            self._schedules[schedule_id] = updated
            self._write_schedules_unlocked()
            return updated

    def cancel_schedule(self, schedule_id: str, *, now: datetime) -> bool:
        with self._lock:
            self.load()
            schedule = self._schedules.get(schedule_id)
            if schedule is None or schedule.status is ScheduleStatus.CANCELLED:
                return False
            moment = to_utc(now)
            updated = schedule.model_copy(
                update={
                    "status": ScheduleStatus.CANCELLED,
                    "next_fire_at": None,
                    "version": schedule.version + 1,
                    "updated_at": moment,
                }
            )
            self._schedules[schedule_id] = updated
            self._write_schedules_unlocked()
            if self._cancel_pending_for_schedule_unlocked(
                schedule_id, moment, "schedule_cancelled"
            ):
                self._write_triggers_unlocked()
            return True

    def modify_schedule(
        self,
        schedule_id: str,
        *,
        now: datetime,
        timing: ScheduleTiming | None = None,
        timezone: str | None = None,
        payload: dict[str, Any] | None = None,
        missed_policy: MissedPolicy | None = None,
        catch_up_limit: int | None = None,
        missed_grace_seconds: float | None = None,
        scope: str | None = None,
    ) -> ScheduleDefinition:
        with self._lock:
            self.load()
            schedule = self._schedules.get(schedule_id)
            if schedule is None:
                raise KeyError(schedule_id)
            if schedule.status in (ScheduleStatus.CANCELLED, ScheduleStatus.COMPLETED):
                raise ValueError(f"cannot modify schedule in status {schedule.status}")
            changes: dict[str, Any] = {}
            timing_changed = False
            if timing is not None and timing != schedule.timing:
                changes["timing"] = timing
                timing_changed = True
            if timezone is not None and timezone.strip() != schedule.timezone:
                resolved = resolve_timezone(timezone)
                changes["timezone"] = str(resolved.key)
                timing_changed = True
            if payload is not None and payload != schedule.payload:
                changes["payload"] = copy.deepcopy(payload)
            if missed_policy is not None and missed_policy != schedule.missed_policy:
                changes["missed_policy"] = missed_policy
            if catch_up_limit is not None and catch_up_limit != schedule.catch_up_limit:
                if not (1 <= catch_up_limit <= 100):
                    raise ValueError("catch_up_limit must be within 1..100")
                changes["catch_up_limit"] = catch_up_limit
            if (
                missed_grace_seconds is not None
                and missed_grace_seconds != schedule.missed_grace_seconds
            ):
                if not (0.0 <= missed_grace_seconds <= 86400.0):
                    raise ValueError("missed_grace_seconds must be within 0..86400")
                changes["missed_grace_seconds"] = missed_grace_seconds
            if scope is not None and scope != schedule.scope:
                if not scope.strip():
                    raise ValueError("scope must not be empty")
                changes["scope"] = scope.strip()
            if not changes:
                return schedule
            moment = to_utc(now)
            changes["version"] = schedule.version + 1
            changes["updated_at"] = moment
            updated = schedule.model_copy(update=changes)
            if timing_changed:
                updated = updated.model_copy(
                    update={"next_fire_at": initial_next_fire(updated, now=moment)}
                )
            self._schedules[schedule_id] = updated
            self._write_schedules_unlocked()
            if self._cancel_pending_for_schedule_unlocked(schedule_id, moment, "schedule_modified"):
                self._write_triggers_unlocked()
            return updated

    # ------------------------------------------------------------ 触发记录

    def get_trigger(self, trigger_id: str) -> TriggerRecord | None:
        with self._lock:
            self.load()
            return self._triggers.get(trigger_id)

    def find_trigger_by_dedupe(self, dedupe_key: str) -> TriggerRecord | None:
        with self._lock:
            self.load()
            trigger_id = self._dedupe.get(dedupe_key)
            return self._triggers.get(trigger_id) if trigger_id is not None else None

    def list_triggers(
        self,
        *,
        schedule_id: str | None = None,
        kind: ScheduleKind | None = None,
        status: TriggerStatus | None = None,
        origin: TriggerOrigin | None = None,
        rule_id: str | None = None,
    ) -> list[TriggerRecord]:
        with self._lock:
            self.load()
            items: list[TriggerRecord] = []
            for trigger in self._triggers.values():
                if schedule_id is not None and trigger.schedule_id != schedule_id:
                    continue
                if kind is not None and trigger.schedule_kind is not kind:
                    continue
                if status is not None and trigger.status is not status:
                    continue
                if origin is not None and trigger.origin is not origin:
                    continue
                if rule_id is not None and trigger.rule_id != rule_id:
                    continue
                items.append(trigger)
            items.sort(key=lambda t: (t.scheduled_for, t.fired_at, t.id))
            return items

    def record_trigger(self, trigger: TriggerRecord) -> tuple[TriggerRecord, bool]:
        """持久化触发记录（先落盘触发实例）。

        返回 `(record, created)`：同一 `dedupe_key` 已存在时返回已有记录且
        `created=False`，重复扫描不会产生重复触发记录。
        """
        with self._lock:
            self.load()
            existing_id = self._dedupe.get(trigger.dedupe_key)
            if existing_id is not None and existing_id in self._triggers:
                return self._triggers[existing_id], False
            if trigger.id in self._triggers:
                existing = self._triggers[trigger.id]
                if existing.dedupe_key == trigger.dedupe_key:
                    return existing, False
                raise SchedulerStateError(
                    f"trigger id collision without matching dedupe_key: {trigger.id}"
                )
            self._triggers[trigger.id] = trigger
            self._dedupe[trigger.dedupe_key] = trigger.id
            self._prune_unlocked(to_utc(self._clock.now()))
            self._write_triggers_unlocked()
            return trigger, True

    def transition_trigger(
        self,
        trigger_id: str,
        new_status: TriggerStatus,
        *,
        now: datetime,
        detail: str | None = None,
    ) -> TriggerRecord:
        """把 `PENDING` 触发记录一次性转为终态（确认/跳过/取消/异常）。

        终态不可再次迁移（避免同一个触发被反复确认或重放）；需要重试语义时由消费方
        用稳定 `trigger_id` 做自己的幂等键，而不是回退触发记录状态。
        """
        if new_status not in TERMINAL_TRIGGER_STATUSES:
            raise ValueError(f"invalid trigger terminal status: {new_status}")
        with self._lock:
            self.load()
            trigger = self._triggers.get(trigger_id)
            if trigger is None:
                raise KeyError(trigger_id)
            if trigger.status is not TriggerStatus.PENDING:
                raise ValueError(f"trigger {trigger_id} is already terminal ({trigger.status})")
            moment = to_utc(now)
            updated = trigger.model_copy(
                update={
                    "status": new_status,
                    "detail": detail if detail is not None else trigger.detail,
                    "processed_at": moment,
                    "updated_at": moment,
                }
            )
            self._triggers[trigger_id] = updated
            self._prune_unlocked(moment)
            self._write_triggers_unlocked()
            return self._triggers[trigger_id]

    def confirm_trigger(
        self, trigger_id: str, *, now: datetime, detail: str | None = None
    ) -> TriggerRecord:
        return self.transition_trigger(trigger_id, TriggerStatus.PROCESSED, now=now, detail=detail)

    def skip_trigger(
        self, trigger_id: str, *, now: datetime, detail: str | None = None
    ) -> TriggerRecord:
        return self.transition_trigger(trigger_id, TriggerStatus.SKIPPED, now=now, detail=detail)

    def cancel_trigger(
        self, trigger_id: str, *, now: datetime, detail: str | None = None
    ) -> TriggerRecord:
        return self.transition_trigger(trigger_id, TriggerStatus.CANCELLED, now=now, detail=detail)

    def fail_trigger(
        self, trigger_id: str, *, now: datetime, detail: str | None = None
    ) -> TriggerRecord:
        return self.transition_trigger(trigger_id, TriggerStatus.FAILED, now=now, detail=detail)

    def stale_triggers(self) -> list[TriggerRecord]:
        """返回当前 `PENDING` 但对应定义已修改/取消/暂停/丢失的过期触发记录。

        只检查时间调度来源的触发；事件触发的过期判定由事件服务根据规则状态/版本处理
        （本存储不认识规则定义，不能把事件触发误判成"调度定义丢失"）。
        """
        with self._lock:
            self.load()
            stale: list[TriggerRecord] = []
            for trigger in self._triggers.values():
                if trigger.status is not TriggerStatus.PENDING:
                    continue
                if trigger.origin is not TriggerOrigin.SCHEDULE:
                    continue
                schedule = self._schedules.get(trigger.schedule_id or "")
                if (
                    schedule is None
                    or schedule.version != trigger.schedule_version
                    or schedule.status in (ScheduleStatus.CANCELLED, ScheduleStatus.PAUSED)
                ):
                    stale.append(trigger)
            stale.sort(key=lambda t: (t.scheduled_for, t.fired_at, t.id))
            return stale

    def cancel_pending_for_rule(self, rule_id: str, *, now: datetime, detail: str) -> int:
        """规则暂停/修改/取消时，把该规则下仍 `PENDING` 的事件触发记录转 `CANCELLED`。

        与 `_cancel_pending_for_schedule_unlocked` 同一套状态迁移语义；返回变更条数。
        """
        with self._lock:
            self.load()
            moment = to_utc(now)
            changed = 0
            for trigger in list(self._triggers.values()):
                if trigger.origin is not TriggerOrigin.EVENT or trigger.rule_id != rule_id:
                    continue
                if trigger.status is not TriggerStatus.PENDING:
                    continue
                self._triggers[trigger.id] = trigger.model_copy(
                    update={
                        "status": TriggerStatus.CANCELLED,
                        "detail": detail,
                        "processed_at": moment,
                        "updated_at": moment,
                    }
                )
                changed += 1
            if changed:
                self._write_triggers_unlocked()
            return changed

    def _cancel_pending_for_schedule_unlocked(
        self, schedule_id: str, now: datetime, detail: str
    ) -> int:
        changed = 0
        for trigger in list(self._triggers.values()):
            if trigger.schedule_id != schedule_id:
                continue
            if trigger.status is not TriggerStatus.PENDING:
                continue
            self._triggers[trigger.id] = trigger.model_copy(
                update={
                    "status": TriggerStatus.CANCELLED,
                    "detail": detail,
                    "processed_at": now,
                    "updated_at": now,
                }
            )
            changed += 1
        return changed

    def _prune_unlocked(self, now: datetime) -> None:
        """有界保留：待处理按调度定义/规则限流，终态历史按全局上限淘汰最旧。"""
        pending_by_schedule: dict[str, list[TriggerRecord]] = {}
        for trigger in self._triggers.values():
            if trigger.status is TriggerStatus.PENDING:
                if trigger.origin is TriggerOrigin.EVENT:
                    group = f"rule:{trigger.rule_id}"
                else:
                    group = trigger.schedule_id or ""
                pending_by_schedule.setdefault(group, []).append(trigger)
        for items in pending_by_schedule.values():
            if len(items) <= self.max_pending_per_schedule:
                continue
            ordered = sorted(items, key=lambda t: (t.scheduled_for, t.fired_at, t.id))
            overflow = len(ordered) - self.max_pending_per_schedule
            for old in ordered[:overflow]:
                self._triggers[old.id] = old.model_copy(
                    update={
                        "status": TriggerStatus.SKIPPED,
                        "detail": "superseded_by_retention",
                        "processed_at": now,
                        "updated_at": now,
                    }
                )
        terminal = [
            trigger
            for trigger in self._triggers.values()
            if trigger.status in TERMINAL_TRIGGER_STATUSES
        ]
        if len(terminal) > self.max_history:
            terminal.sort(key=lambda t: (t.scheduled_for, t.fired_at, t.id))
            for old in terminal[: len(terminal) - self.max_history]:
                self._triggers.pop(old.id, None)
                if self._dedupe.get(old.dedupe_key) == old.id:
                    self._dedupe.pop(old.dedupe_key, None)

    # ------------------------------------------------------------ 兼容辅助


def legacy_reminder_fields(schedule: ScheduleDefinition) -> dict[str, Any]:
    """把一条 REMINDER 调度定义投影成旧提醒字段（兼容视图/测试辅助）。"""
    timing = schedule.timing
    due_at = schedule.next_fire_at
    if due_at is None:
        due_at = timing.run_at or timing.first_fire_at or schedule.created_at
    interval: float | None = None
    if timing.type is ScheduleType.FIXED_INTERVAL:
        interval = timing.interval_seconds
    return {
        "id": schedule.id,
        "text": str(schedule.payload.get("text", "")),
        "kind": "once" if timing.type is ScheduleType.ONE_SHOT else "recurring",
        "due_at": due_at.isoformat(),
        "created_at": schedule.created_at.isoformat(),
        "interval": interval,
        "done": schedule.status is ScheduleStatus.COMPLETED,
        "last_fired_at": (
            schedule.last_fired_at.isoformat() if schedule.last_fired_at is not None else None
        ),
        "fire_count": schedule.fire_count,
    }


__all__ = [
    "SchedulerStateError",
    "SchedulerStore",
    "legacy_reminder_fields",
]
