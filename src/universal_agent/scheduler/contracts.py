"""统一调度数据契约、时间计算与主动通知载荷。

本模块只做**数据与纯时间计算**，不碰磁盘也不碰事件循环：

- **调度定义（`ScheduleDefinition`）**与**触发实例（`TriggerRecord`）**分离：
  一个"每天 8 点"的长期服务只有一条定义，每次到点产生一条独立触发实例。
  长期服务定义不等于 UA-1 Goal——Goal 是目标进度事实，调度定义只是时间规则。
- 三类调度对象（`REMINDER` / `TASK` / `HEARTBEAT`）共用同一套定义、时间计算、
  调度生命周期与触发记录；不建设三套定时器。
- 时间规则支持：一次性指定时刻、固定间隔、本地每日时刻、本地每周若干星期 + 时刻。
  固定间隔按 UTC 经过时长推进；每日/每周按 IANA 时区里的**墙上时间**推进
  （跨夏令时不会漂移成另一个钟点）。
- 所有持久化时间统一为带时区的 UTC；未带时区的时间拒绝解析，避免"到底按谁的本机时区"
  这种不可复现的歧义。
- 默认错过策略保守且有界：`COALESCE`（多次错过合并为一次补偿），另有 `SKIP`
  与带上限的 `CATCH_UP`。`missed_grace_seconds` 是正常轮询延迟的容忍窗口，
  用来区分"晚了几秒"与"停机错过"。
"""

from __future__ import annotations

import copy
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from typing import Any, Self

from pydantic import Field, TypeAdapter, ValidationError, field_validator, model_validator

from universal_agent.kernel.clock import parse_iso_utc, resolve_timezone, to_utc
from universal_agent.model.types import StrictModel
from universal_agent.scheduler.cron import CronError, next_cron_after, parse_cron, recent_cron_times

# 事件名与 notice 载荷刻意**不 import `agent`**：事件名是跨域字符串契约，
# 不让调度契约绑定运行时的事件常量。提醒的载荷就是"一句话 + 来源"，自己定义一个同样形状的模型即可；
# 事件名与前端约定一致，SSE 转发 model_dump 后与 runtime 的 NoticeRaised 完全同形。
EVENT_NOTICE = "agent/notice"

# cron 到期窗口最多枚举的实例数（防止长时间停机 + 高频表达式在 tick 中爆炸）。
_CRON_DUE_LIMIT = 1000


class ScheduleKind(StrEnum):
    """调度对象类别：三类共用同一套调度机制，只是触发后的消费者不同。"""

    REMINDER = "reminder"
    TASK = "task"
    HEARTBEAT = "heartbeat"
    SCHEDULE = "schedule"


class ScheduleType(StrEnum):
    """时间规则类型。"""

    ONE_SHOT = "one_shot"
    FIXED_INTERVAL = "fixed_interval"
    DAILY = "daily"
    WEEKLY = "weekly"
    CRON = "cron"


class ScheduleStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    CANCELLED = "cancelled"
    COMPLETED = "completed"


class MissedPolicy(StrEnum):
    """错过触发策略。

    - `SKIP`：最近一次应触发时刻延迟超过容忍窗口时跳过全部积压并推进到未来；
      未超窗时只触发最近一次到期实例。
    - `COALESCE`（默认）：把到期实例合并为一次补偿触发（最近一次计划时刻），
      避免关机几天后突然爆发。
    - `CATCH_UP`：在 `catch_up_limit` 上限内逐个补偿最近的到期实例，其余跳过。
    """

    SKIP = "skip"
    COALESCE = "coalesce"
    CATCH_UP = "catch_up"


class TriggerStatus(StrEnum):
    PENDING = "pending"
    PROCESSED = "processed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    FAILED = "failed"


TERMINAL_TRIGGER_STATUSES: frozenset[TriggerStatus] = frozenset(
    {
        TriggerStatus.PROCESSED,
        TriggerStatus.SKIPPED,
        TriggerStatus.CANCELLED,
        TriggerStatus.FAILED,
    }
)


class TriggerReason(StrEnum):
    SCHEDULED = "scheduled"
    MISSED_COALESCE = "missed_coalesce"
    MISSED_CATCH_UP = "missed_catch_up"
    # 外部事件命中规则产生的触发（TASK-04）：时间/事件两类触发共享同一记录与状态机。
    EVENT_MATCH = "event_match"


class TriggerOrigin(StrEnum):
    """触发记录的来源：时间调度（TASK-03）或外部事件命中规则（TASK-04）。

    两类来源共用 `TriggerRecord` 身份/状态/恢复契约与同一持久化触发库；
    事件触发**不伪造** `ScheduleDefinition` 调度记录，而是通过 `event_id` /
    `rule_id` / `rule_version` 关联原始事件与规则版本。
    """

    SCHEDULE = "schedule"
    EVENT = "event"


class ReminderNotice(StrictModel):
    """到点提醒的通知载荷。

    **身份与批次**：`reminder_id` 是提醒的稳定身份（跨轮次、跨重启都不变）；
    `fire_count` 是这条提醒的第几次触发（从 1 开始）。两者合起来（`fire_key`）
    是消费方做**幂等去重**的键——同一条提醒被投递两次时，那是同一个 `fire_key`。
    `trigger_id` 是对应的持久化触发记录 id（TASK-03 起提供），未来需要严格幂等的
    消费方应优先使用它。

    **三个时刻必须分清**，混用会让"为什么晚了 40 分钟"永远查不出来：

    - `scheduled_for`：**原本**该响的时刻，即触发实例记录的 `scheduled_for`。
    - `fired_at`：**实际**触发时刻（触发记录落盘时刻）。它总是 `>= scheduled_for`，
      差值就是调度延迟（轮询间隔 + 事件循环繁忙 + 停机错过）。
    - `next_due_at`：下一次该响的时刻。一次性提醒为 `None`（没有下一次了）。

    **这些字段不提供投递保证。** 目前仍是"落盘触发记录后 emit"，事件总线是
    隔离派发；通知持久化与客户端离线可靠投递是 TASK-09 的范围，本期不声称实现。
    """

    text: str
    source: str = "reminder"
    reminder_id: str = Field(min_length=1)
    fire_count: int = Field(ge=1)
    scheduled_for: datetime
    fired_at: datetime
    next_due_at: datetime | None = None
    trigger_id: str | None = None
    # 发起该提醒的会话 id（`reminder_create` 从工具上下文记录）。到点后调度器据此把
    # 「提醒已触发」写回该会话日志；通过 HTTP / 旧数据创建的提醒没有会话，为 None。
    session_id: str | None = None

    @property
    def fire_key(self) -> str:
        """去重键：`<reminder_id>#<fire_count>`。"""
        return f"{self.reminder_id}#{self.fire_count}"


# ------------------------------------------------------------------ 基础校验

# 时间基础函数（`to_utc` / `resolve_timezone` / `parse_iso_utc`）已统一到
# `kernel.clock`，这里继续导出前两者以保持既有 import 路径兼容。


def _utc_field(value: datetime | None) -> datetime | None:
    return None if value is None else to_utc(value)


class ScheduleTiming(StrictModel):
    """时间规则。字段按 `type` 严格区分：多填无关字段视为非法（拒绝静默忽略）。"""

    type: ScheduleType
    # one_shot
    run_at: datetime | None = None
    # fixed_interval
    first_fire_at: datetime | None = None
    interval_seconds: float | None = None
    # daily / weekly（本地墙上时间）
    hour: int | None = None
    minute: int | None = None
    weekdays: tuple[int, ...] = ()
    # cron（5 字段：分 时 日 月 周）；与其它类型字段严格互斥
    cron: str | None = None

    @field_validator("run_at", "first_fire_at", mode="after")
    @classmethod
    def _aware_datetimes(cls, value: datetime | None) -> datetime | None:
        return _utc_field(value)

    @model_validator(mode="after")
    def _validate_shape(self) -> Self:
        if self.type is ScheduleType.ONE_SHOT:
            if self.run_at is None:
                raise ValueError("one_shot requires run_at")
            if (
                self.first_fire_at is not None
                or self.interval_seconds is not None
                or self.hour is not None
                or self.minute is not None
                or self.weekdays
                or self.cron is not None
            ):
                raise ValueError("one_shot must not set interval/calendar fields")
        elif self.type is ScheduleType.FIXED_INTERVAL:
            if self.first_fire_at is None:
                raise ValueError("fixed_interval requires first_fire_at")
            if (
                self.interval_seconds is None
                or not math.isfinite(self.interval_seconds)
                or self.interval_seconds <= 0
            ):
                raise ValueError("fixed_interval requires a positive finite interval_seconds")
            if (
                self.run_at is not None
                or self.hour is not None
                or self.minute is not None
                or self.weekdays
                or self.cron is not None
            ):
                raise ValueError("fixed_interval must not set one_shot/calendar fields")
        elif self.type is ScheduleType.DAILY:
            if self.hour is None or self.minute is None:
                raise ValueError("daily requires hour and minute")
            if not (0 <= self.hour <= 23 and 0 <= self.minute <= 59):
                raise ValueError("daily hour/minute out of range")
            if (
                self.run_at is not None
                or self.first_fire_at is not None
                or self.interval_seconds is not None
                or self.weekdays
                or self.cron is not None
            ):
                raise ValueError("daily must not set one_shot/interval/weekday fields")
        elif self.type is ScheduleType.WEEKLY:
            if self.hour is None or self.minute is None:
                raise ValueError("weekly requires hour and minute")
            if not (0 <= self.hour <= 23 and 0 <= self.minute <= 59):
                raise ValueError("weekly hour/minute out of range")
            if not self.weekdays:
                raise ValueError("weekly requires at least one weekday (1=Mon..7=Sun)")
            if any(day < 1 or day > 7 for day in self.weekdays):
                raise ValueError("weekly weekdays must be in 1..7 (1=Mon..7=Sun)")
            if (
                self.run_at is not None
                or self.first_fire_at is not None
                or self.interval_seconds is not None
                or self.cron is not None
            ):
                raise ValueError("weekly must not set one_shot/interval fields")
            self.weekdays = tuple(sorted(set(self.weekdays)))
        elif self.type is ScheduleType.CRON:
            if not self.cron or not self.cron.strip():
                raise ValueError("cron requires a 5-field cron expression")
            if (
                self.run_at is not None
                or self.first_fire_at is not None
                or self.interval_seconds is not None
                or self.hour is not None
                or self.minute is not None
                or self.weekdays
            ):
                raise ValueError("cron must not set one_shot/interval/calendar fields")
            normalized_cron = " ".join(self.cron.split())
            try:
                parse_cron(normalized_cron)
            except CronError as exc:
                raise ValueError(str(exc)) from exc
            self.cron = normalized_cron
        return self


class ScheduleDefinition(StrictModel):
    """一条长期调度定义（不是一次触发）。

    `version` 是配置版本：时间规则、时区、业务参数、策略或状态发生实质变更时 +1。
    触发记录保存创建时的 `schedule_version`，用于识别"配置修改/取消后已过期的触发"。
    `fire_count` / `last_fired_at` 是运行推进状态，不改变配置版本。
    """

    id: str = Field(min_length=1)
    kind: ScheduleKind
    # 所属工作区/作用域。当前默认 "local"；未来可按 workspace 隔离调度视图。
    scope: str = Field(default="local", min_length=1)
    timezone: str = "UTC"
    timing: ScheduleTiming
    status: ScheduleStatus = ScheduleStatus.ACTIVE
    next_fire_at: datetime | None = None
    missed_policy: MissedPolicy = MissedPolicy.COALESCE
    catch_up_limit: int = Field(default=3, ge=1, le=100)
    # 正常轮询延迟容忍窗口；超过它才算"错过触发"。
    missed_grace_seconds: float = Field(default=60.0, ge=0.0, le=86400.0)
    payload: dict[str, Any] = Field(default_factory=dict)
    version: int = Field(default=1, ge=1)
    fire_count: int = Field(default=0, ge=0)
    last_fired_at: datetime | None = None
    # 游标与最后一个实例标识同文件提交。历史裁剪后不得拿更早的记录冒充它。
    last_trigger_id: str | None = None
    last_skipped_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    correlation_id: str | None = None

    @field_validator("timezone", mode="after")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        resolve_timezone(value)
        return value.strip()

    @field_validator(
        "next_fire_at",
        "last_fired_at",
        "last_skipped_at",
        "created_at",
        "updated_at",
        mode="after",
    )
    @classmethod
    def _aware_datetimes(cls, value: datetime | None) -> datetime | None:
        return _utc_field(value)

    @property
    def execution_bound(self) -> bool:
        root = self.payload.get("execution_root")
        return isinstance(root, str) and bool(root.strip())

    @property
    def prompt_limit(self) -> int | None:
        value = self.payload.get("max_runs")
        if self.kind is ScheduleKind.SCHEDULE and type(value) is int and value > 0:
            return value
        return None


# ------------------------------------------------------------------ 旧提醒兼容纯投影

_TIMEDELTA_ADAPTER: TypeAdapter[timedelta] = TypeAdapter(timedelta)


def encode_legacy_interval(interval: timedelta | None) -> float | None:
    """旧提醒 `interval` 编码为 JSON 秒数。"""
    return None if interval is None else interval.total_seconds()


def interval_from_seconds(seconds: float) -> timedelta:
    """旧提醒秒数 → `timedelta`（不校验正数，由模型/调用方决定）。"""
    return timedelta(seconds=seconds)


def decode_legacy_interval(value: Any) -> timedelta | None:
    """旧提醒 `interval` 宽松解析（空值 / 秒数 / ISO duration），保留历史兼容口径。"""
    if value is None:
        return None
    if isinstance(value, timedelta):
        return value
    if isinstance(value, bool):
        raise ValueError("interval must be seconds or ISO duration, not bool")
    if isinstance(value, (int, float)):
        if value <= 0:
            raise ValueError("interval must be positive")
        return interval_from_seconds(float(value))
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
        return interval_from_seconds(seconds)
    raise ValueError(f"invalid interval: {value!r}")


def timing_for_legacy_reminder(
    *, kind: str, due_at: datetime, interval_seconds: float | None = None
) -> ScheduleTiming:
    """旧提醒 once / recurring 字段 → 统一 `ScheduleTiming`（纯转换）。"""
    moment = to_utc(due_at)
    if kind == "once":
        return ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=moment)
    if interval_seconds is None or interval_seconds <= 0:
        raise ValueError("recurring reminder requires a positive interval")
    return ScheduleTiming(
        type=ScheduleType.FIXED_INTERVAL,
        first_fire_at=moment,
        interval_seconds=interval_seconds,
    )


@dataclass(frozen=True, slots=True)
class LegacyReminderView:
    """`ScheduleDefinition` → 旧提醒字段的纯视图（刻意不含 `session_id`）。"""

    id: str
    text: str
    kind: str
    due_at: datetime
    created_at: datetime
    interval: float | None
    done: bool
    last_fired_at: datetime | None
    fire_count: int


def legacy_reminder_view(schedule: ScheduleDefinition) -> LegacyReminderView:
    """把 REMINDER 调度定义投影成旧提醒视图（旧 API 与旧 JSON 共用）。"""
    timing = schedule.timing
    due_at = schedule.next_fire_at
    if due_at is None:
        due_at = timing.run_at or timing.first_fire_at or schedule.created_at
    interval: float | None = None
    if timing.type is ScheduleType.FIXED_INTERVAL:
        interval = timing.interval_seconds
    return LegacyReminderView(
        id=schedule.id,
        text=str(schedule.payload.get("text", "")),
        kind="once" if timing.type is ScheduleType.ONE_SHOT else "recurring",
        due_at=due_at,
        created_at=schedule.created_at,
        interval=interval,
        done=schedule.status is ScheduleStatus.COMPLETED,
        last_fired_at=schedule.last_fired_at,
        fire_count=schedule.fire_count,
    )


def legacy_reminder_fields(schedule: ScheduleDefinition) -> dict[str, Any]:
    """旧 `reminders.json` 单条记录的 JSON 形状（时间统一 ISO 字符串）。"""
    view = legacy_reminder_view(schedule)
    return {
        "id": view.id,
        "text": view.text,
        "kind": view.kind,
        "due_at": view.due_at.isoformat(),
        "created_at": view.created_at.isoformat(),
        "interval": view.interval,
        "done": view.done,
        "last_fired_at": (
            view.last_fired_at.isoformat() if view.last_fired_at is not None else None
        ),
        "fire_count": view.fire_count,
    }


def dedupe_key_for(schedule_id: str, schedule_version: int, scheduled_for: datetime) -> str:
    """同一调度定义版本 + 同一计划时刻 = 同一个触发实例。"""
    return f"{schedule_id}|v{schedule_version}|{to_utc(scheduled_for).isoformat()}"


def trigger_id_for(schedule_id: str, schedule_version: int, scheduled_for: datetime) -> str:
    """由去重键派生的稳定触发 ID（重复扫描/重启得到同一个 id）。"""
    return _trigger_id_from_key(dedupe_key_for(schedule_id, schedule_version, scheduled_for))


def _trigger_id_from_key(key: str) -> str:
    digest = sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"trg_{digest}"


def event_dedupe_key_for(event_id: str, rule_id: str, rule_version: int) -> str:
    """同一原始事件 + 同一版本规则 = 同一个事件触发实例（不同规则相互独立）。"""
    return f"event|{event_id}|{rule_id}|v{rule_version}"


def event_trigger_id_for(event_id: str, rule_id: str, rule_version: int) -> str:
    """事件触发的稳定 ID（由 event+rule+version 去重键派生）。"""
    return _trigger_id_from_key(event_dedupe_key_for(event_id, rule_id, rule_version))


class TriggerRecord(StrictModel):
    """一次实际触发的持久化记录。

    字段对应验收要求：稳定唯一身份 `id`、调度定义 id/版本、计划触发时间、
    实际触发时间、触发类型（`schedule_kind` + `trigger_reason`）、当前处理状态、
    必要关联信息（`scope` / `payload` / `correlation_id`）。

    TASK-04 起两类来源共享本记录与同一状态机（`origin` 区分）：

    - `SCHEDULE`：时间调度触发（TASK-03），携带 `schedule_id/schedule_version/schedule_kind`；
    - `EVENT`：外部事件命中规则触发，**不伪造**调度定义；`schedule_id` /
      `schedule_version` / `schedule_kind` 为空，改为携带 `event_id` / `event_type` /
      `rule_id` / `rule_version` / `subject`，`scheduled_for` 表示原始事件的
      `occurred_at`，`fired_at` 表示触发记录实际落盘时刻。

    两类字段按 `origin` 严格互斥（缺字段或多填都会被校验拒绝），避免半时间半事件的
    模糊记录混进持久化库。
    """

    id: str = Field(min_length=1)
    dedupe_key: str = Field(min_length=1)
    origin: TriggerOrigin = TriggerOrigin.SCHEDULE
    # —— 时间调度来源（origin=SCHEDULE 时必填）——
    schedule_id: str | None = Field(default=None, min_length=1)
    schedule_version: int | None = Field(default=None, ge=1)
    schedule_kind: ScheduleKind | None = None
    # —— 外部事件来源（origin=EVENT 时必填 event_id/rule_id/rule_version）——
    event_id: str | None = Field(default=None, min_length=1)
    event_type: str | None = Field(default=None, min_length=1)
    rule_id: str | None = Field(default=None, min_length=1)
    rule_version: int | None = Field(default=None, ge=1)
    subject: str | None = None
    trigger_reason: TriggerReason = TriggerReason.SCHEDULED
    scheduled_for: datetime
    # 触发记录实际落盘（真正被调度器/事件服务触发）的时刻。
    fired_at: datetime
    # 该调度定义的第几次触发（与 ReminderNotice.fire_count 对齐，从 1 开始）。
    fire_count: int = Field(default=0, ge=0)
    status: TriggerStatus = TriggerStatus.PENDING
    scope: str = Field(default="local", min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    correlation_id: str | None = None
    # COALESCE 时表示合并了多少个到期实例（其余策略按单实例记 0/1）。
    missed_count: int = Field(default=0, ge=0)
    missed_count_lower_bound: bool = False
    # 旧版 PENDING 可能已经投递。只有显式执行先认领协议的新提示才可派发。
    delivery_guarded: bool = False
    claimed_at: datetime | None = None
    # 新建会话的实际主键不能由提示词预填，也不能挪进计划 payload 改写历史。
    delivery_session_id: str | None = Field(default=None, min_length=1)
    processed_at: datetime | None = None
    updated_at: datetime | None = None
    detail: str | None = None

    @field_validator(
        "scheduled_for",
        "fired_at",
        "claimed_at",
        "processed_at",
        "updated_at",
        mode="after",
    )
    @classmethod
    def _aware_datetimes(cls, value: datetime | None) -> datetime | None:
        return _utc_field(value)

    @model_validator(mode="after")
    def _validate_origin_shape(self) -> Self:
        if self.delivery_guarded and not self.is_prompt:
            raise ValueError("only scheduled prompts support delivery claims")
        if self.claimed_at is not None and not self.delivery_guarded:
            raise ValueError("delivery claim without protocol marker")
        if self.delivery_session_id is not None and self.claimed_at is None:
            raise ValueError("delivery target without claim")
        event_fields = (
            self.event_id,
            self.event_type,
            self.rule_id,
            self.rule_version,
            self.subject,
        )
        if self.origin is TriggerOrigin.SCHEDULE:
            if (
                self.schedule_id is None
                or self.schedule_version is None
                or self.schedule_kind is None
            ):
                raise ValueError(
                    "schedule trigger requires schedule_id, schedule_version and schedule_kind"
                )
            if any(item is not None for item in event_fields):
                raise ValueError("schedule trigger must not carry event/rule fields")
            if self.trigger_reason is TriggerReason.EVENT_MATCH:
                raise ValueError("schedule trigger reason must not be event_match")
        else:
            if self.event_id is None or self.rule_id is None or self.rule_version is None:
                raise ValueError("event trigger requires event_id, rule_id and rule_version")
            if self.trigger_reason is not TriggerReason.EVENT_MATCH:
                raise ValueError("event trigger requires trigger_reason=event_match")
            if any(
                item is not None
                for item in (self.schedule_id, self.schedule_version, self.schedule_kind)
            ):
                raise ValueError("event trigger must not carry schedule fields")
        return self

    @property
    def is_prompt(self) -> bool:
        return self.origin is TriggerOrigin.SCHEDULE and self.schedule_kind is ScheduleKind.SCHEDULE

    @property
    def delivery_uncertain(self) -> bool:
        return (
            self.is_prompt
            and self.status is TriggerStatus.PENDING
            and (not self.delivery_guarded or self.claimed_at is not None)
        )


def is_stale_schedule_trigger(schedule: ScheduleDefinition | None, trigger: TriggerRecord) -> bool:
    """时间调度来源的待处理触发是否已过期（定义缺失/版本变化/已取消或暂停）。"""
    return (
        schedule is None
        or schedule.kind is not trigger.schedule_kind
        or schedule.version != trigger.schedule_version
        or schedule.status in (ScheduleStatus.CANCELLED, ScheduleStatus.PAUSED)
    )


def build_trigger_record(
    schedule: ScheduleDefinition,
    *,
    scheduled_for: datetime,
    fired_at: datetime,
    reason: TriggerReason,
    fire_count: int,
    missed_count: int = 0,
) -> TriggerRecord:
    """按调度定义生成一条触发记录（尚未落盘）。"""
    scheduled = to_utc(scheduled_for)
    fired = to_utc(fired_at)
    key = dedupe_key_for(schedule.id, schedule.version, scheduled)
    return TriggerRecord(
        id=trigger_id_for(schedule.id, schedule.version, scheduled),
        dedupe_key=key,
        schedule_id=schedule.id,
        schedule_version=schedule.version,
        schedule_kind=schedule.kind,
        delivery_guarded=schedule.kind is ScheduleKind.SCHEDULE,
        trigger_reason=reason,
        scheduled_for=scheduled,
        fired_at=fired,
        fire_count=fire_count,
        status=TriggerStatus.PENDING,
        scope=schedule.scope,
        payload=copy.deepcopy(schedule.payload),
        correlation_id=schedule.correlation_id,
        missed_count=missed_count,
        missed_count_lower_bound=schedule.timing.type is ScheduleType.CRON
        and missed_count > _CRON_DUE_LIMIT,
    )


# ------------------------------------------------------------------ 时间计算


@dataclass(frozen=True, slots=True)
class Occurrence:
    scheduled_for: datetime
    reason: TriggerReason = TriggerReason.SCHEDULED
    missed_count: int = 0


@dataclass(frozen=True, slots=True)
class DuePlan:
    """一次扫描对某条活动调度定义的推进计划。"""

    occurrences: tuple[Occurrence, ...]
    next_fire_at: datetime | None
    complete: bool = False
    skipped: int = 0


def resolve_local_time(tz_name: str, day: date, hour: int, minute: int) -> datetime:
    """把某地某天的墙上时间解析成 UTC 时刻。

    - 夏令时回拨造成的重复本地时间（歧义）：取**较早**的那一次（fold=0）。
    - 夏令时前跳造成的不存在本地时间（空洞）：平移到空洞结束后的**第一个有效本地分钟**
      （例如 America/New_York 2026-03-08 02:30 → 03:00 EDT）。
    """
    tz = resolve_timezone(tz_name)
    naive = datetime(day.year, day.month, day.day, hour, minute)
    candidate = naive.replace(tzinfo=tz, fold=0)
    roundtrip = candidate.astimezone(UTC).astimezone(tz)
    if (roundtrip.year, roundtrip.month, roundtrip.day, roundtrip.hour, roundtrip.minute) == (
        day.year,
        day.month,
        day.day,
        hour,
        minute,
    ):
        return candidate.astimezone(UTC)
    probe = naive
    for _ in range(24 * 60):
        probe += timedelta(minutes=1)
        attached = probe.replace(tzinfo=tz, fold=0)
        rt = attached.astimezone(UTC).astimezone(tz)
        if (rt.year, rt.month, rt.day, rt.hour, rt.minute) == (
            probe.year,
            probe.month,
            probe.day,
            probe.hour,
            probe.minute,
        ):
            return attached.astimezone(UTC)
    raise ValueError(f"cannot resolve local time {naive.isoformat()} in {tz_name!r}")


def _next_local_occurrence(
    tz_name: str,
    moment: datetime,
    hour: int,
    minute: int,
    weekdays: set[int] | None,
    *,
    inclusive: bool,
) -> datetime:
    tz = resolve_timezone(tz_name)
    local_date = moment.astimezone(tz).date()
    for offset in range(0, 15):
        day = local_date + timedelta(days=offset)
        if weekdays is not None and day.isoweekday() not in weekdays:
            continue
        candidate = resolve_local_time(tz_name, day, hour, minute)
        if inclusive and candidate >= moment:
            return candidate
        if not inclusive and candidate > moment:
            return candidate
    raise ValueError("no upcoming occurrence found")


def _next_fixed_interval_after(
    current: datetime, interval_seconds: float, moment: datetime
) -> datetime:
    """固定间隔按 UTC 经过时长推进，严格大于 moment。"""
    if current > moment:
        return current
    elapsed = (moment - current).total_seconds()
    steps = math.floor(elapsed / interval_seconds) + 1
    candidate = current + timedelta(seconds=steps * interval_seconds)
    while candidate <= moment:
        candidate += timedelta(seconds=interval_seconds)
    return candidate


def initial_next_fire(schedule: ScheduleDefinition, *, now: datetime) -> datetime | None:
    """新定义/改时间规则后的首次触发时刻。

    one_shot / fixed_interval 尊重给定的首触发时刻（允许在过去，交给错过策略处理）；
    daily / weekly 取 now 之后（含 now）的第一个本地墙上时间。
    """
    timing = schedule.timing
    moment = to_utc(now)
    if timing.type is ScheduleType.ONE_SHOT:
        assert timing.run_at is not None
        return timing.run_at
    if timing.type is ScheduleType.FIXED_INTERVAL:
        assert timing.first_fire_at is not None
        return timing.first_fire_at
    if timing.type is ScheduleType.CRON:
        assert timing.cron is not None
        return next_cron_after(parse_cron(timing.cron), schedule.timezone, moment, inclusive=True)
    assert timing.hour is not None and timing.minute is not None
    weekdays = set(timing.weekdays) if timing.type is ScheduleType.WEEKLY else None
    return _next_local_occurrence(
        schedule.timezone,
        moment,
        timing.hour,
        timing.minute,
        weekdays,
        inclusive=True,
    )


def next_future_after(
    schedule: ScheduleDefinition, *, occurrence: datetime, now: datetime
) -> datetime | None:
    """给定刚触发/刚跳过的计划时刻 occurrence，计算严格晚于 max(now, occurrence) 的下一次。"""
    timing = schedule.timing
    if timing.type is ScheduleType.ONE_SHOT:
        return None
    current = to_utc(occurrence)
    moment = max(to_utc(now), current)
    if timing.type is ScheduleType.FIXED_INTERVAL:
        assert timing.interval_seconds is not None
        return _next_fixed_interval_after(current, timing.interval_seconds, moment)
    if timing.type is ScheduleType.CRON:
        assert timing.cron is not None
        return next_cron_after(parse_cron(timing.cron), schedule.timezone, moment, inclusive=False)
    assert timing.hour is not None and timing.minute is not None
    weekdays = set(timing.weekdays) if timing.type is ScheduleType.WEEKLY else None
    return _next_local_occurrence(
        schedule.timezone,
        moment,
        timing.hour,
        timing.minute,
        weekdays,
        inclusive=False,
    )


def _due_window(
    schedule: ScheduleDefinition, now: datetime
) -> tuple[int, datetime, Callable[[int], datetime] | None]:
    """计算当前到期窗口：`(due_count, latest_due, nth_latest)`。

    `nth_latest(i)` 返回倒数第 i 个到期实例（i=0 即 latest_due）。调用方保证
    `schedule.next_fire_at is not None and schedule.next_fire_at <= now`。
    """
    timing = schedule.timing
    tz_name = schedule.timezone
    current = schedule.next_fire_at
    assert current is not None
    if timing.type is ScheduleType.FIXED_INTERVAL:
        assert timing.interval_seconds is not None
        interval = timing.interval_seconds
        elapsed = (now - current).total_seconds()
        due_count = math.floor(elapsed / interval) + 1
        latest_due = current + timedelta(seconds=(due_count - 1) * interval)
        while latest_due > now and due_count > 1:
            due_count -= 1
            latest_due = current + timedelta(seconds=(due_count - 1) * interval)

        def nth_fixed(i: int) -> datetime:
            return latest_due - timedelta(seconds=i * interval)

        return due_count, latest_due, nth_fixed

    if timing.type is ScheduleType.CRON:
        assert timing.cron is not None
        spec = parse_cron(timing.cron)
        # 多取一项标明计数下界；倒序求最近窗口，不能把最早 1000 项当成最近项。
        times = recent_cron_times(spec, tz_name, current, now, limit=_CRON_DUE_LIMIT + 1)
        if not times:
            return 0, current, None
        due_count = len(times)

        def nth_cron(i: int) -> datetime:
            return times[i]

        return due_count, times[0], nth_cron

    hour = timing.hour
    minute = timing.minute
    assert hour is not None and minute is not None
    tz = resolve_timezone(tz_name)
    end_date = now.astimezone(tz).date()
    if timing.type is ScheduleType.DAILY:
        start_date = current.astimezone(tz).date()
        days = (end_date - start_date).days
        if days < 0:
            return 0, current, None
        today_occ = resolve_local_time(tz_name, end_date, hour, minute)
        if today_occ <= now:
            daily_latest_date = end_date
            daily_latest_due = today_occ
            due_count = days + 1
        else:
            daily_latest_date = end_date - timedelta(days=1)
            daily_latest_due = resolve_local_time(tz_name, daily_latest_date, hour, minute)
            due_count = days
        if due_count < 1 or daily_latest_due < current:
            return 0, current, None

        def nth_daily(i: int) -> datetime:
            return resolve_local_time(tz_name, daily_latest_date - timedelta(days=i), hour, minute)

        return due_count, daily_latest_due, nth_daily

    # WEEKLY
    weekdays = set(timing.weekdays)
    weekly_latest_date: date | None = None
    weekly_latest_due: datetime | None = None
    for offset in range(0, 15):
        day = end_date - timedelta(days=offset)
        if day.isoweekday() not in weekdays:
            continue
        candidate = resolve_local_time(tz_name, day, hour, minute)
        if candidate <= now:
            weekly_latest_date = day
            weekly_latest_due = candidate
            break
    if weekly_latest_date is None or weekly_latest_due is None or weekly_latest_due < current:
        return 0, current, None
    start_date = current.astimezone(tz).date()
    latest_day: date = weekly_latest_date
    total_days = (latest_day - start_date).days + 1
    if total_days <= 0:
        return 0, current, None
    full_weeks, remainder = divmod(total_days, 7)
    due_count = full_weeks * len(weekdays) + sum(
        1 for i in range(remainder) if (start_date + timedelta(days=i)).isoweekday() in weekdays
    )
    if due_count < 1:
        return 0, current, None

    def nth_weekly(i: int) -> datetime:
        seen = 0
        day = latest_day
        while True:
            if day.isoweekday() in weekdays:
                if seen == i:
                    return resolve_local_time(tz_name, day, hour, minute)
                seen += 1
            day -= timedelta(days=1)

    return due_count, weekly_latest_due, nth_weekly


def plan_due(schedule: ScheduleDefinition, now: datetime) -> DuePlan:
    """对一条活动调度定义计算：该产生哪些触发实例，以及推进后的 next_fire_at。"""
    moment = to_utc(now)
    current = schedule.next_fire_at
    if current is None or current > moment:
        return DuePlan(occurrences=(), next_fire_at=current)
    grace = timedelta(seconds=schedule.missed_grace_seconds)
    timing = schedule.timing
    policy = schedule.missed_policy

    if timing.type is ScheduleType.ONE_SHOT:
        late = (moment - current) > grace
        if policy is MissedPolicy.SKIP and late:
            return DuePlan(occurrences=(), next_fire_at=None, complete=True, skipped=1)
        reason = TriggerReason.SCHEDULED
        missed = 0
        if late:
            reason = (
                TriggerReason.MISSED_COALESCE
                if policy is MissedPolicy.COALESCE
                else TriggerReason.MISSED_CATCH_UP
            )
            missed = 1
        return DuePlan(
            occurrences=(Occurrence(current, reason, missed_count=missed),),
            next_fire_at=None,
            complete=True,
            skipped=0,
        )

    due_count, latest_due, nth_latest = _due_window(schedule, moment)
    if due_count < 1 or nth_latest is None:
        # 计算窗口没命中（例如 DST 折叠边界），保守地不触发并把 next 推到未来。
        next_fire = next_future_after(schedule, occurrence=current, now=moment)
        return DuePlan(occurrences=(), next_fire_at=next_fire, skipped=0)
    latest_late = (moment - latest_due) > grace
    occurrences: list[Occurrence] = []
    skipped = 0
    if policy is MissedPolicy.SKIP:
        if latest_late:
            skipped = due_count
        else:
            occurrences.append(Occurrence(latest_due, TriggerReason.SCHEDULED, 0))
            skipped = due_count - 1
    elif policy is MissedPolicy.COALESCE:
        coalesced = due_count > 1 or latest_late
        reason = TriggerReason.MISSED_COALESCE if coalesced else TriggerReason.SCHEDULED
        occurrences.append(
            Occurrence(
                latest_due,
                reason,
                missed_count=due_count if coalesced else 0,
            )
        )
        skipped = due_count - 1
    else:  # CATCH_UP
        limit = min(due_count, schedule.catch_up_limit)
        skipped = due_count - limit
        times = [nth_latest(i) for i in range(limit)]
        times.reverse()
        for occurrence_time in times:
            late = (moment - occurrence_time) > grace
            occurrences.append(
                Occurrence(
                    occurrence_time,
                    TriggerReason.MISSED_CATCH_UP if late else TriggerReason.SCHEDULED,
                    missed_count=1 if late else 0,
                )
            )
    next_fire = next_future_after(schedule, occurrence=latest_due, now=moment)
    return DuePlan(
        occurrences=tuple(occurrences),
        next_fire_at=next_fire,
        complete=False,
        skipped=skipped,
    )


__all__ = [
    "EVENT_NOTICE",
    "TERMINAL_TRIGGER_STATUSES",
    "DuePlan",
    "LegacyReminderView",
    "MissedPolicy",
    "Occurrence",
    "ReminderNotice",
    "ScheduleDefinition",
    "ScheduleKind",
    "ScheduleStatus",
    "ScheduleTiming",
    "ScheduleType",
    "TriggerOrigin",
    "TriggerReason",
    "TriggerRecord",
    "TriggerStatus",
    "build_trigger_record",
    "decode_legacy_interval",
    "dedupe_key_for",
    "encode_legacy_interval",
    "event_dedupe_key_for",
    "event_trigger_id_for",
    "initial_next_fire",
    "interval_from_seconds",
    "is_stale_schedule_trigger",
    "legacy_reminder_fields",
    "legacy_reminder_view",
    "next_future_after",
    "parse_iso_utc",
    "plan_due",
    "resolve_local_time",
    "resolve_timezone",
    "timing_for_legacy_reminder",
    "to_utc",
    "trigger_id_for",
]
