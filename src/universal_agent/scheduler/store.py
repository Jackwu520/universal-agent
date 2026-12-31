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
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError, field_validator, model_validator

from universal_agent.kernel.clock import (
    Clock,
    SystemClock,
)
from universal_agent.kernel.fs import atomic_write_text as _atomic_write_text
from universal_agent.kernel.fs import read_json_array
from universal_agent.model.types import StrictModel
from universal_agent.scheduler.contracts import (
    TERMINAL_TRIGGER_STATUSES,
    MissedPolicy,
    ScheduleDefinition,
    ScheduleKind,
    ScheduleStatus,
    ScheduleTiming,
    TriggerOrigin,
    TriggerRecord,
    TriggerStatus,
    decode_legacy_interval,
    dedupe_key_for,
    initial_next_fire,
    is_stale_schedule_trigger,
    legacy_reminder_fields,
    resolve_timezone,
    timing_for_legacy_reminder,
    to_utc,
    trigger_id_for,
)

_LOGGER = logging.getLogger(__name__)


class SchedulerStateError(ValueError):
    """持久化调度状态损坏/不可解析（fail-closed）。"""


class ScheduleChanged(ValueError):
    """物化期间原配置或游标已失效，放弃旧批次。"""


def _utc_checked(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return to_utc(value)


def _write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2), durable=True)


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
        return decode_legacy_interval(value)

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
            # 写失败可能发生在 replace 前，也可能在目录 fsync 或旧投影时。
            # 不猜哪份已提交；下次访问在同一锁内从两份权威文件重新构建。
            self._schedules.clear()
            self._triggers.clear()
            self._dedupe.clear()
            self._load_errors.clear()
            if self.schedules_path.exists():
                raw = read_json_array(
                    self.schedules_path, label="schedules", error=SchedulerStateError
                )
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
                raw = read_json_array(
                    self.triggers_path, label="triggers", error=SchedulerStateError
                )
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

    def _migrate_legacy_unlocked(self) -> None:
        legacy_path = self.legacy_reminders_path
        assert legacy_path is not None
        raw = read_json_array(legacy_path, label="legacy reminders", error=SchedulerStateError)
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
            timing = timing_for_legacy_reminder(
                kind=old.kind,
                due_at=old.due_at,
                interval_seconds=(None if old.interval is None else old.interval.total_seconds()),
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
        try:
            payload = [schedule.model_dump(mode="json") for schedule in self._schedules.values()]
            _write_json(self.schedules_path, payload)
            if project_legacy:
                self._write_legacy_projection_unlocked()
        except BaseException:
            self._loaded = False
            raise

    def _write_triggers_unlocked(self) -> None:
        try:
            payload = [trigger.model_dump(mode="json") for trigger in self._triggers.values()]
            _write_json(self.triggers_path, payload)
        except BaseException:
            self._loaded = False
            raise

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
        _write_json(path, items)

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
        expected: ScheduleDefinition,
        next_fire_at: datetime | None,
        complete: bool,
        fired_count: int,
        fired_at: datetime | None,
        now: datetime,
        last_trigger_id: str | None = None,
        skipped: bool = False,
    ) -> ScheduleDefinition:
        with self._lock:
            self.load()
            schedule = self._schedules.get(schedule_id)
            if schedule is None:
                raise KeyError(schedule_id)
            if schedule != expected or schedule.status is not ScheduleStatus.ACTIVE:
                return schedule
            changes: dict[str, Any] = {
                "next_fire_at": None if next_fire_at is None else to_utc(next_fire_at),
                "updated_at": to_utc(now),
                "last_skipped_at": to_utc(now) if skipped else None,
            }
            limit = schedule.prompt_limit
            if complete or (limit is not None and schedule.fire_count + fired_count >= limit):
                changes["status"] = ScheduleStatus.COMPLETED
                changes["next_fire_at"] = None
            if fired_count > 0:
                changes["fire_count"] = schedule.fire_count + fired_count
                changes["last_trigger_id"] = last_trigger_id
                if fired_at is not None:
                    changes["last_fired_at"] = to_utc(fired_at)
            updated = schedule.model_copy(update=changes)
            self._schedules[schedule_id] = updated
            self._write_schedules_unlocked()
            return updated

    def settle_prompt_limits(self, *, now: datetime) -> None:
        """最后一轮已结算才撤销；重启补收尾，绝不按旧实例裸 ID 撤销新配置。"""
        with self._lock:
            self.load()
            waiting = {
                (row.schedule_id, row.schedule_version)
                for row in self._triggers.values()
                if row.is_prompt and row.status is TriggerStatus.PENDING
            }
            for schedule in list(self._schedules.values()):
                limit = schedule.prompt_limit
                if (
                    limit is not None
                    and schedule.status is ScheduleStatus.COMPLETED
                    and schedule.fire_count >= limit
                    and (schedule.id, schedule.version) not in waiting
                ):
                    self._set_schedule_status_unlocked(schedule, ScheduleStatus.CANCELLED, now)

    def _set_schedule_status_unlocked(
        self,
        schedule: ScheduleDefinition,
        target: ScheduleStatus,
        now: datetime,
        *,
        forbidden: tuple[ScheduleStatus, ...] = (),
        conflict_msg: str = "",
        cancel_pending_detail: str | None = None,
    ) -> ScheduleDefinition | None:
        """调用方已持锁并 load：校验终态、version+1 迁移，先写 schedules 再写 triggers。

        已是目标态时返回 `None`（幂等，不写盘）；取消时额外清 `next_fire_at`。
        """
        if schedule.status in forbidden:
            raise ValueError(conflict_msg)
        if schedule.status is target:
            return None
        moment = to_utc(now)
        changes: dict[str, Any] = {
            "status": target,
            "version": schedule.version + 1,
            "updated_at": moment,
        }
        if target is ScheduleStatus.CANCELLED:
            changes["next_fire_at"] = None
        updated = schedule.model_copy(update=changes)
        self._schedules[schedule.id] = updated
        self._write_schedules_unlocked()
        if cancel_pending_detail is not None and self._cancel_pending_for_schedule_unlocked(
            schedule.id, moment, cancel_pending_detail
        ):
            self._write_triggers_unlocked()
        return updated

    def _check_version_unlocked(self, schedule_id: str, expected_version: int | None) -> None:
        if expected_version is not None:
            current = self._schedules.get(schedule_id)
            if current is None or current.version != expected_version:
                raise ScheduleChanged("schedule changed; refresh before acting")

    def pause_schedule(
        self, schedule_id: str, *, now: datetime, expected_version: int | None = None
    ) -> ScheduleDefinition:
        with self._lock:
            self.load()
            self._check_version_unlocked(schedule_id, expected_version)
            schedule = self._schedules.get(schedule_id)
            if schedule is None:
                raise KeyError(schedule_id)
            updated = self._set_schedule_status_unlocked(
                schedule,
                ScheduleStatus.PAUSED,
                now,
                forbidden=(ScheduleStatus.CANCELLED, ScheduleStatus.COMPLETED),
                conflict_msg=f"cannot pause schedule in status {schedule.status}",
                cancel_pending_detail="schedule_paused",
            )
            return updated if updated is not None else schedule

    def resume_schedule(
        self, schedule_id: str, *, now: datetime, expected_version: int | None = None
    ) -> ScheduleDefinition:
        with self._lock:
            self.load()
            self._check_version_unlocked(schedule_id, expected_version)
            schedule = self._schedules.get(schedule_id)
            if schedule is None:
                raise KeyError(schedule_id)
            updated = self._set_schedule_status_unlocked(
                schedule,
                ScheduleStatus.ACTIVE,
                now,
                forbidden=(ScheduleStatus.CANCELLED, ScheduleStatus.COMPLETED),
                conflict_msg=f"cannot resume schedule in status {schedule.status}",
            )
            return updated if updated is not None else schedule

    def cancel_schedule(
        self, schedule_id: str, *, now: datetime, expected_version: int | None = None
    ) -> bool:
        with self._lock:
            self.load()
            self._check_version_unlocked(schedule_id, expected_version)
            schedule = self._schedules.get(schedule_id)
            if schedule is None or schedule.status is ScheduleStatus.CANCELLED:
                return False
            return (
                self._set_schedule_status_unlocked(
                    schedule,
                    ScheduleStatus.CANCELLED,
                    now,
                    cancel_pending_detail="schedule_cancelled",
                )
                is not None
            )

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
            if trigger.is_prompt:
                schedule = self._schedules.get(trigger.schedule_id or "")
                if (
                    schedule is None
                    or is_stale_schedule_trigger(schedule, trigger)
                    or schedule.next_fire_at is None
                    or schedule.next_fire_at > trigger.scheduled_for
                    or trigger.fire_count <= schedule.fire_count
                ):
                    raise ScheduleChanged("scheduled prompt no longer due")
            self._triggers[trigger.id] = trigger
            self._dedupe[trigger.dedupe_key] = trigger.id
            self._prune_unlocked(to_utc(self._clock.now()))
            self._write_triggers_unlocked()
            return trigger, True

    def _prompt_current_unlocked(self, trigger: TriggerRecord) -> bool:
        schedule = self._schedules.get(trigger.schedule_id or "")
        return (
            trigger.is_prompt
            and trigger.delivery_guarded
            and trigger.status is TriggerStatus.PENDING
            and self._triggers.get(trigger.id) == trigger
            and schedule is not None
            and not is_stale_schedule_trigger(schedule, trigger)
            and trigger.payload == schedule.payload
            and trigger.scope == schedule.scope
            and trigger.id == trigger_id_for(schedule.id, schedule.version, trigger.scheduled_for)
            and trigger.dedupe_key
            == dedupe_key_for(schedule.id, schedule.version, trigger.scheduled_for)
            and self._dedupe.get(trigger.dedupe_key) == trigger.id
            and 0 < trigger.fire_count <= schedule.fire_count
            and (schedule.next_fire_at is None or schedule.next_fire_at > trigger.scheduled_for)
        )

    def claim_prompt(self, trigger: TriggerRecord, *, now: datetime) -> TriggerRecord | None:
        """只在推进落盘后，按同一实例比较并持久认领。无租约，重启绝不重新发放。"""
        with self._lock:
            self.load()
            if trigger.claimed_at is not None or not self._prompt_current_unlocked(trigger):
                return None
            moment = to_utc(now)
            claimed = trigger.model_copy(update={"claimed_at": moment, "updated_at": moment})
            self._triggers[trigger.id] = claimed
            self._write_triggers_unlocked()
            return claimed

    def prompt_current(self, trigger: TriggerRecord) -> bool:
        with self._lock:
            self.load()
            return trigger.claimed_at is not None and self._prompt_current_unlocked(trigger)

    @contextmanager
    def guard_prompt_commit(self, trigger: TriggerRecord) -> Iterator[None]:
        """与暂停、撤销、改配置用同一把锁；仅容纳同步复检和一次替换，禁止 await。"""
        with self._lock:
            if not self.prompt_current(trigger):
                raise PermissionError("定时触发已失效，未提交文件")
            yield

    def bind_prompt_target(self, claim: TriggerRecord, target: str) -> TriggerRecord | None:
        """在任何模型调用前持久固定实际收件者。只有原认领能绑定，不能重绑。"""
        with self._lock:
            self.load()
            if (
                not target
                or claim.claimed_at is None
                or claim.delivery_session_id is not None
                or not self._prompt_current_unlocked(claim)
                or (
                    claim.payload.get("new_session") is not True
                    and target != claim.payload.get("session_id")
                )
            ):
                return None
            bound = claim.model_copy(update={"delivery_session_id": target})
            self._triggers[claim.id] = bound
            self._write_triggers_unlocked()
            return bound

    def transition_trigger(
        self,
        trigger_id: str,
        new_status: TriggerStatus,
        *,
        now: datetime,
        detail: str | None = None,
        claim: TriggerRecord | None = None,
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
            # 消费者收到的是绑定前的完整认领。只允许上面一次性追加的目标字段不同。
            if (
                claim is not None
                and claim.delivery_session_id is None
                and trigger.delivery_session_id
            ):
                claim = claim.model_copy(
                    update={"delivery_session_id": trigger.delivery_session_id}
                )
            if (
                trigger.delivery_uncertain
                or claim is not None
                or (trigger.is_prompt and new_status is TriggerStatus.PROCESSED)
            ) and (claim != trigger or trigger.claimed_at is None):
                raise ValueError("prompt delivery claim missing or stale")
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
            # 较早实例晚结算时，可能刚好已落入裁剪区间。
            return updated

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
                if is_stale_schedule_trigger(schedule, trigger):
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
            changed = self._cancel_pending_unlocked(
                lambda trigger: (
                    trigger.origin is TriggerOrigin.EVENT and trigger.rule_id == rule_id
                ),
                moment,
                detail,
            )
            if changed:
                self._write_triggers_unlocked()
            return changed

    def _cancel_pending_for_schedule_unlocked(
        self, schedule_id: str, now: datetime, detail: str
    ) -> int:
        return self._cancel_pending_unlocked(
            lambda trigger: trigger.schedule_id == schedule_id, now, detail
        )

    def _cancel_pending_unlocked(
        self,
        matches: Callable[[TriggerRecord], bool],
        now: datetime,
        detail: str,
    ) -> int:
        changed = 0
        for trigger in list(self._triggers.values()):
            if (
                trigger.status is not TriggerStatus.PENDING
                or trigger.delivery_uncertain
                or not matches(trigger)
            ):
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
        if changed:
            self._prune_unlocked(now)
        return changed

    def _prune_unlocked(self, now: datetime) -> None:
        """有界保留：待处理按调度定义/规则限流，终态历史按全局上限淘汰最旧。"""
        pending_by_schedule: dict[str, list[TriggerRecord]] = {}
        for trigger in self._triggers.values():
            if trigger.status is TriggerStatus.PENDING and not trigger.delivery_uncertain:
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


__all__ = [
    "SchedulerStateError",
    "SchedulerStore",
    "legacy_reminder_fields",
]
