"""Heartbeat（TASK-06）数据契约：任务、调度模式、预算、检查记录与配置。

设计边界（与任务书 §架构约束一致）：

- **只描述数据与纯校验**：不碰磁盘、不 import `platform/bootstrap` 或 `interfaces`；
  调度仍由 `UnifiedScheduler`（`ScheduleKind.HEARTBEAT`）回答"何时触发"，会话/目标/
  记忆仍由既有 `SessionLog` / `Goal` / `MemoryStore` 承载，不另建第二套任务或记忆系统。
- **用户授权是边界**：任务的 `objective` / `exploration_directions` 是用户给定的目标与
  探索方向；模型只能在这些方向内提出下一步检查与建议，不能通过任何参数扩大权限、
  预算或修改用户手动设置的调度时间（由服务层权威校验，模型输出只作候选）。
- **资源预算**：每任务可配置更严的预算，但不能突破全局配置上限；默认值保守有界
  （频率、Token、单次时长、并发），并保留注意力/免打扰参数供通知意图复用 TASK-05
  的同一套口径。
"""

from __future__ import annotations

import math
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, time
from enum import StrEnum
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator

from universal_agent.agent.intelligence.contracts.types import StrictModel
from universal_agent.platform.infrastructure.scheduler.contracts import to_utc

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_TASK_ID_RE = re.compile(r"^hb_[0-9a-f]{8,16}$")
_CHECK_ID_RE = re.compile(r"^chk_[0-9a-f]{8,24}$")
_CHANGE_ID_RE = re.compile(r"^chg_[0-9a-f]{8,24}$")


class HeartbeatTaskStatus(StrEnum):
    """长期关注任务状态。只有 `ACTIVE` 的任务会被认知心跳唤醒模型。"""

    ACTIVE = "active"
    PAUSED = "paused"
    CANCELLED = "cancelled"


class HeartbeatScheduleMode(StrEnum):
    """每任务独立的调度模式（TASK-06 模式 3）。

    - `fixed`：固定周期（`FIXED_INTERVAL`），按用户配置的周期反复触发；
    - `idle`：固定周期触发，但仅在用户与任务主会话都空闲时执行（否则让位跳过）；
    - `agent`：Agent 自主安排下次检查时间（一次性调度；缺省时按回退间隔兜底）；
    - `event`：仅外部事件触发（规则载荷携带 `heartbeat_task_id`），无定时调度；
    - `combined`：定时（Agent 自主安排/回退）+ 外部事件组合，同一任务合并去重。
    """

    FIXED = "fixed"
    IDLE = "idle"
    AGENT = "agent"
    EVENT = "event"
    COMBINED = "combined"

    @property
    def has_timed_schedule(self) -> bool:
        return self is not HeartbeatScheduleMode.EVENT

    @property
    def fixed_periodic(self) -> bool:
        return self in (HeartbeatScheduleMode.FIXED, HeartbeatScheduleMode.IDLE)

    @property
    def agent_schedulable(self) -> bool:
        return self in (HeartbeatScheduleMode.AGENT, HeartbeatScheduleMode.COMBINED)


class ScheduleOwner(StrEnum):
    """当前下一次检查时间由谁决定：用户手动设置优先，Agent 不得覆盖。"""

    SYSTEM = "system"
    AGENT = "agent"
    USER = "user"


class ResourcePolicy(StrEnum):
    """后台心跳与用户实时交互冲突时的资源策略（TASK-06 §6）。"""

    # 交互时后台暂停让位（用户活跃即跳过本次检查）。
    YIELD = "yield"
    # 允许并行（仍受会话锁与并发上限约束）。
    PARALLEL = "parallel"
    # 默认：按资源与优先级动态分配——用户实时交互优先于普通后台探索。
    DYNAMIC = "dynamic"


class CheckStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    TIMEOUT = "timeout"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class CheckOutcome(StrEnum):
    """一次认知心跳的候选结论（模型可通过 `heartbeat_report` 提交）。"""

    CONTINUE = "continue"
    POSTPONE = "postpone"
    SUGGEST = "suggest"
    NO_ACTION = "no_action"


class HeartbeatConfigError(ValueError):
    """Heartbeat 配置非法（启动即失败，不带病运行）。"""


def _parse_hhmm(value: str) -> time:
    match = _HHMM_RE.match(value.strip())
    if match is None:
        raise ValueError(f"time must be HH:MM, got {value!r}")
    return time(int(match.group(1)), int(match.group(2)))


class HeartbeatConfig(StrictModel):
    """Heartbeat 全局运行配置（由 Settings 单向装配）。"""

    enabled: bool = True
    # 预约时间的硬边界：Agent / 用户/系统生成的下一次检查都必须落在 [now+min, now+max]。
    min_interval_s: float = Field(default=60.0, gt=0, le=31_536_000)
    max_interval_s: float = Field(default=604_800.0, gt=0, le=31_536_000)
    default_interval_s: float = Field(default=3_600.0, gt=0, le=31_536_000)
    # 单次检查的墙钟时长上限与 Token 预算（超时强制取消本轮）。
    max_check_duration_s: float = Field(default=120.0, gt=0, le=7_200)
    max_tokens_per_check: int = Field(default=32_000, ge=1)
    max_tokens_per_day: int = Field(default=200_000, ge=1)
    # 频率与并发上限（无符合条件任务时不调用模型）。
    max_checks_per_day: int = Field(default=48, ge=0)
    max_concurrent_checks: int = Field(default=1, ge=1, le=16)
    resource_policy: ResourcePolicy = ResourcePolicy.DYNAMIC
    # 历史与台账有界保留。
    max_history_per_task: int = Field(default=50, ge=1, le=1_000)
    max_history: int = Field(default=2_000, ge=1, le=100_000)
    max_changes_per_task: int = Field(default=100, ge=1, le=1_000)
    max_tasks: int = Field(default=200, ge=1, le=10_000)
    # 通知意图复用 TASK-05 注意力口径（免打扰窗口 / 冷却 / 每日上限）。
    notification_daily_limit: int = Field(default=3, ge=0)
    notification_cooldown_s: float = Field(default=86_400.0, ge=0, le=31_536_000)
    dnd_start: str | None = None
    dnd_end: str | None = None
    timezone: str = "UTC"

    @field_validator(
        "min_interval_s",
        "max_interval_s",
        "default_interval_s",
        "max_check_duration_s",
        "notification_cooldown_s",
    )
    @classmethod
    def _finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("heartbeat config numbers must be finite")
        return value

    @model_validator(mode="after")
    def _validate_ranges(self) -> HeartbeatConfig:
        if self.min_interval_s > self.max_interval_s:
            raise ValueError("min_interval_s must be <= max_interval_s")
        if not (self.min_interval_s <= self.default_interval_s <= self.max_interval_s):
            raise ValueError("default_interval_s must lie within [min_interval_s, max_interval_s]")
        if (self.dnd_start is None) != (self.dnd_end is None):
            raise ValueError("dnd_start and dnd_end must be configured together")
        if self.dnd_start is not None and self.dnd_end is not None:
            _parse_hhmm(self.dnd_start)
            _parse_hhmm(self.dnd_end)
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone: {self.timezone!r}") from exc
        return self

    # —— 复用 TASK-05 的时间口径 ——

    def local_datetime(self, now: datetime) -> datetime:
        return to_utc(now).astimezone(ZoneInfo(self.timezone))

    def local_day_key(self, now: datetime) -> str:
        return self.local_datetime(now).date().isoformat()

    def in_dnd(self, now: datetime) -> bool:
        if self.dnd_start is None or self.dnd_end is None:
            return False
        start = _parse_hhmm(self.dnd_start)
        end = _parse_hhmm(self.dnd_end)
        if start == end:
            return False
        local = self.local_datetime(now).time()
        if start < end:
            return start <= local < end
        return local >= start or local < end


class HeartbeatBudget(StrictModel):
    """任务级预算（省略表示沿用全局上限；只能比全局更严，服务层校验）。"""

    max_checks_per_day: int | None = Field(default=None, ge=1)
    max_tokens_per_day: int | None = Field(default=None, ge=1)
    max_tokens_per_check: int | None = Field(default=None, ge=1)
    max_duration_s: float | None = Field(default=None, gt=0, le=7_200)

    @field_validator("max_duration_s")
    @classmethod
    def _finite_duration(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("max_duration_s must be finite")
        return value


class HeartbeatNotificationPref(StrictModel):
    """任务的主动通知偏好；完整可靠投递留 TASK-09，本期只落通知意图。"""

    mode: Literal["realtime", "digest", "smart", "off"] = "smart"


class HeartbeatTask(StrictModel):
    """一个长期关注任务（独立主会话、目标、授权方向、调度配置与执行投影）。"""

    task_id: str = Field(pattern=r"^hb_[0-9a-f]{8,16}$")
    title: str = Field(min_length=1, max_length=120)
    objective: str = Field(min_length=1, max_length=2_000)
    # 用户授权的探索方向：模型自主提议的方向必须是其中之一（不区分大小写精确匹配）。
    exploration_directions: tuple[str, ...] = ()
    # 可选显式授权引用：非空时每次唤醒前都必须仍被 ProactiveAuthorizer 认可。
    authorization_ref: str | None = Field(default=None, max_length=200)
    scope: str = Field(default="local", min_length=1, max_length=120)
    # 该长期任务唯一的主会话；空表示首次检查时创建并持久化绑定，后续复用。
    session_id: str | None = Field(default=None, max_length=120)
    status: HeartbeatTaskStatus = HeartbeatTaskStatus.ACTIVE
    schedule_mode: HeartbeatScheduleMode = HeartbeatScheduleMode.AGENT
    schedule_owner: ScheduleOwner = ScheduleOwner.SYSTEM
    agent_schedule_allowed: bool = True
    schedule_id: str | None = None
    interval_seconds: float | None = Field(default=None, gt=0, le=31_536_000)
    next_check_at: datetime | None = None
    last_check_at: datetime | None = None
    last_check_id: str | None = None
    last_outcome: CheckOutcome | None = None
    last_result_summary: str | None = Field(default=None, max_length=600)
    last_schedule_reason: str | None = Field(default=None, max_length=500)
    resource_policy: ResourcePolicy | None = None
    priority: Literal["normal", "high"] = "normal"
    budget: HeartbeatBudget = Field(default_factory=HeartbeatBudget)
    notification: HeartbeatNotificationPref = Field(default_factory=HeartbeatNotificationPref)
    config_version: int = Field(default=1, ge=1)
    created_at: datetime
    updated_at: datetime
    created_by: str = Field(default="user", min_length=1, max_length=120)

    @field_validator("next_check_at", "last_check_at", "created_at", "updated_at", mode="after")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        return None if value is None else to_utc(value)

    @field_validator("title", "objective", "scope", "created_by", mode="after")
    @classmethod
    def _strip(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("value must not be blank")
        return cleaned

    @field_validator("exploration_directions", mode="after")
    @classmethod
    def _clean_directions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in value:
            item = raw.strip()
            if not item:
                continue
            key = item.casefold()
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(item)
        if len(cleaned) > 20:
            raise ValueError("at most 20 exploration directions")
        return tuple(cleaned)

    @field_validator("authorization_ref", mode="after")
    @classmethod
    def _clean_ref(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class CheckRecord(StrictModel):
    """一次心跳检查的持久化记录（跳过、超时、失败、被中断都留痕）。"""

    check_id: str = Field(pattern=r"^chk_[0-9a-f]{8,24}$")
    task_id: str = Field(pattern=r"^hb_[0-9a-f]{8,16}$")
    trigger_id: str | None = None
    trigger_origin: str = "schedule"
    schedule_id: str | None = None
    config_version: int | None = None
    status: CheckStatus = CheckStatus.RUNNING
    outcome: CheckOutcome | None = None
    summary: str = Field(default="", max_length=1_000)
    suggestion: str | None = Field(default=None, max_length=2_000)
    direction: str | None = Field(default=None, max_length=200)
    reason: str = Field(default="", max_length=500)
    detail: str | None = Field(default=None, max_length=1_000)
    started_at: datetime
    finished_at: datetime | None = None
    next_check_at: datetime | None = None
    tokens_input: int = Field(default=0, ge=0)
    tokens_output: int = Field(default=0, ge=0)
    steps: int = Field(default=0, ge=0)
    notification: dict[str, Any] | None = None
    policy_notes: tuple[str, ...] = ()

    @field_validator("started_at", "finished_at", "next_check_at", mode="after")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        return None if value is None else to_utc(value)


class HeartbeatChange(StrictModel):
    """配置/调度/状态修改记录：谁改的、改了什么、为什么（可审计）。"""

    change_id: str = Field(pattern=r"^chg_[0-9a-f]{8,24}$")
    task_id: str = Field(pattern=r"^hb_[0-9a-f]{8,16}$")
    at: datetime
    source: Literal["user", "agent", "system"]
    field: str = Field(min_length=1, max_length=120)
    old_value: Any = None
    new_value: Any = None
    reason: str = Field(default="", max_length=500)

    @field_validator("at", mode="after")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        return to_utc(value)


class TaskUsageState(StrictModel):
    """单任务消耗用量（自然日按配置时区切换；累计值跨重启保留）。"""

    task_id: str
    day_key: str = ""
    checks_today: int = Field(default=0, ge=0)
    tokens_today: int = Field(default=0, ge=0)
    total_checks: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)


class NotificationGateState(StrictModel):
    """通知意图的冷却/每日上限状态（与 TASK-05 注意力口径一致）。"""

    task_id: str
    last_at: datetime | None = None
    day_key: str = ""
    count_today: int = Field(default=0, ge=0)

    @field_validator("last_at", mode="after")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        return None if value is None else to_utc(value)


class HeartbeatCheckRequest(StrictModel):
    """交给执行宿主（Runtime/会话）的一次心跳检查请求。"""

    check_id: str
    task_id: str
    session_id: str | None = None
    task_title: str
    prompt: str
    timeout_s: float = Field(gt=0)
    # 本次检查的 Token 输出上限提示（服务层按全局/任务预算取更严者）。
    max_tokens: int | None = Field(default=None, ge=1)
    # 首次检查新建主会话后、进入模型执行前的即时绑定回调：超时/异常/取消时执行宿主
    # 无法返回结果，必须由宿主在会话创建成功后立刻回调服务落盘，避免主会话丢失。
    session_binder: Callable[[str], Awaitable[None]] | None = Field(default=None, exclude=True)


class HeartbeatRunResult(StrictModel):
    """执行宿主返回的一次检查结果（模型调用、Token、会话绑定信息）。"""

    status: Literal["completed", "busy", "failed", "timeout"]
    text: str = ""
    tokens_input: int = Field(default=0, ge=0)
    tokens_output: int = Field(default=0, ge=0)
    steps: int = Field(default=0, ge=0)
    session_id: str | None = None
    session_created: bool = False
    detail: str | None = None


class HeartbeatReportDraft(StrictModel):
    """模型通过 `heartbeat_report` 提交的候选结论（权威字段由服务层写入）。"""

    outcome: CheckOutcome
    summary: str = Field(default="", max_length=1_000)
    suggestion: str | None = Field(default=None, max_length=2_000)
    direction: str | None = Field(default=None, max_length=200)


def new_task_id() -> str:
    import secrets

    return f"hb_{secrets.token_hex(6)}"


def new_check_id() -> str:
    import secrets

    return f"chk_{secrets.token_hex(8)}"


def new_change_id() -> str:
    import secrets

    return f"chg_{secrets.token_hex(6)}"


def utc_now() -> datetime:
    return datetime.now(UTC)


__all__ = [
    "CheckOutcome",
    "CheckRecord",
    "CheckStatus",
    "HeartbeatBudget",
    "HeartbeatChange",
    "HeartbeatCheckRequest",
    "HeartbeatConfig",
    "HeartbeatConfigError",
    "HeartbeatNotificationPref",
    "HeartbeatReportDraft",
    "HeartbeatRunResult",
    "HeartbeatScheduleMode",
    "HeartbeatTask",
    "HeartbeatTaskStatus",
    "NotificationGateState",
    "ResourcePolicy",
    "ScheduleOwner",
    "TaskUsageState",
    "new_change_id",
    "new_check_id",
    "new_task_id",
    "utc_now",
]
