"""统一通知数据契约（TASK-09）。

一条通知完整表达：来源与类型、优先级、标题正文、关联对象、去重标识、
有效期、敏感等级、目标渠道、可用交互动作、投递记录与用户反馈。

设计约束（见 DEC-007）：
- 通知只保存摘要 + 来源引用；完整任务成果仍由原任务系统管理。
- 本模块只依赖 `agent/kernel` 与 `agent/intelligence` 的 StrictModel，不碰上层服务。
- 状态机字段显式区分"渠道接受 / 送达 / 已读 / 批准"——四者互不推导。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import IntEnum, StrEnum
from typing import Any

from pydantic import Field, field_validator

from universal_agent.agent.intelligence.contracts.types import StrictModel


class NoticePriority(IntEnum):
    """四级注意力优先级。数值越大越紧急，便于排序。"""

    P3 = 0  # 主动建议、普通摘要
    P2 = 1  # 普通提醒、任务完成
    P1 = 2  # 重要任务阻塞、待审批事项
    P0 = 3  # 紧急安全、重要设备告警（唯一可突破免打扰的类别）


class NoticeSource(StrEnum):
    REMINDER = "reminder"
    PROACTIVE = "proactive"
    HEARTBEAT = "heartbeat"
    TASK = "task"
    APPROVAL = "approval"
    SYSTEM = "system"
    DIGEST = "digest"


class NoticeType(StrEnum):
    REMINDER_DUE = "reminder_due"
    PROACTIVE_SUGGESTION = "proactive_suggestion"
    PROACTIVE_QUESTION = "proactive_question"
    HEARTBEAT_FINDING = "heartbeat_finding"
    TASK_COMPLETED = "task_completed"
    TASK_FAILED = "task_failed"
    TASK_BLOCKED = "task_blocked"
    APPROVAL_REQUESTED = "approval_requested"
    APPROVAL_APPROVED = "approval_approved"
    APPROVAL_REJECTED = "approval_rejected"
    APPROVAL_EXPIRED = "approval_expired"
    SYSTEM_ERROR = "system_error"
    SECURITY_EVENT = "security_event"
    DAILY_DIGEST = "daily_digest"


class Sensitivity(StrEnum):
    PUBLIC = "public"
    INTERNAL = "internal"
    SENSITIVE = "sensitive"


class DeliveryState(StrEnum):
    """投递状态——严格区分，互不推导。

    CREATED/PENDING：已持久化、尚未提交渠道。
    SUBMITTED：渠道已接受请求（不等于用户收到）。
    DELIVERED：渠道给出可靠送达确认（仅支持确认的渠道可达）。
    DELIVERY_UNKNOWN：渠道无可靠确认能力，提交后结果未知。
    FAILED：投递失败（可手动重发）。
    EXPIRED：超过有效期，不再投递。
    CANCELLED：被显式取消。
    """

    CREATED = "created"
    PENDING = "pending"
    SUBMITTED = "submitted"
    DELIVERED = "delivered"
    DELIVERY_UNKNOWN = "delivery_unknown"
    FAILED = "failed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


TERMINAL_DELIVERY_STATES = frozenset(
    {
        DeliveryState.DELIVERED,
        DeliveryState.DELIVERY_UNKNOWN,
        DeliveryState.EXPIRED,
        DeliveryState.CANCELLED,
    }
)


class NoticeAction(StrEnum):
    """通知交互动作——只表达用户意图，实际变更回原系统执行。"""

    MARK_READ = "mark_read"
    MARK_UNREAD = "mark_unread"
    CONFIRM_RECEIVED = "confirm_received"
    VIEW_TASK = "view_task"
    SNOOZE = "snooze"
    DISMISS = "dismiss"
    ARCHIVE = "archive"
    DELETE = "delete"
    DISABLE_SIMILAR = "disable_similar"
    CONTINUE_TASK = "continue_task"
    OPEN_APPROVAL = "open_approval"


class DeliveryAttempt(StrictModel):
    """一次渠道投递尝试与结果。"""

    channel: str
    at: datetime
    state: DeliveryState
    detail: str = ""
    error: str | None = None


class UserFeedback(StrictModel):
    """用户反馈状态——与投递状态独立维护。

    渠道接受请求 ≠ 送达 ≠ 已读 ≠ 批准；approved 只记录"用户点了批准入口"，
    真正的权限变更由 TASK-08 授权系统执行，本字段不授予任何权限。
    """

    read: bool = False
    read_at: datetime | None = None
    confirmed_received: bool = False
    confirmed_at: datetime | None = None
    resolved: bool = False
    dismissed: bool = False
    snoozed_until: datetime | None = None
    approved: bool | None = None
    responded_at: datetime | None = None
    disabled_similar: bool = False


class Notification(StrictModel):
    """统一通知记录。"""

    id: str
    source: NoticeSource
    type: NoticeType
    priority: NoticePriority
    title: str = Field(max_length=500)
    body: str = Field(max_length=8_000)
    # 关联引用（id 字符串，不 embed 上层对象）
    task_id: str | None = None
    session_id: str | None = None
    approval_id: str | None = None
    event_id: str | None = None
    # 稳定去重键：来源 + 类型 + 业务对象 + 版本，保证重复事件不重复创建
    dedupe_key: str = Field(max_length=512)
    created_at: datetime
    expires_at: datetime | None = None
    sensitivity: Sensitivity = Sensitivity.INTERNAL
    # 目标渠道（空表示先持久化、由渠道策略在投递阶段决定）
    channels: list[str] = Field(default_factory=list)
    actions: list[NoticeAction] = Field(default_factory=list)
    # 产出方已完成的注意力判定（避免通知中心重复计数/重复限流）
    attention: dict[str, Any] = Field(default_factory=dict)
    delivery: DeliveryState = DeliveryState.CREATED
    attempts: list[DeliveryAttempt] = Field(default_factory=list)
    feedback: UserFeedback = Field(default_factory=UserFeedback)
    next_retry_at: datetime | None = None
    retry_count: int = 0
    # 同类聚合计数：首次创建为 1，聚合时递增，不新建重复通知。
    aggregated_count: int = Field(default=1, ge=1)

    @field_validator("channels", mode="before")
    @classmethod
    def _channels_unique(cls, value: Any) -> list[str]:
        if value is None:
            return []
        return list(dict.fromkeys(str(v) for v in value))

    def is_expired(self, now: datetime) -> bool:
        return self.expires_at is not None and now >= self.expires_at

    def is_terminal(self) -> bool:
        return self.delivery in TERMINAL_DELIVERY_STATES


def build_dedupe_key(
    source: NoticeSource,
    type_: NoticeType,
    *,
    task_id: str | None = None,
    session_id: str | None = None,
    approval_id: str | None = None,
    event_id: str | None = None,
    discriminator: str | None = None,
) -> str:
    """稳定去重键：相同来源/类型/业务对象（可选细分）得到同一键。"""
    parts = [
        source.value,
        type_.value,
        f"task={task_id or ''}",
        f"session={session_id or ''}",
        f"approval={approval_id or ''}",
        f"event={event_id or ''}",
    ]
    if discriminator:
        parts.append(f"d={discriminator}")
    return "|".join(parts)


def utcnow() -> datetime:
    return datetime.now(UTC)


def default_expiry(created_at: datetime, *, ttl: timedelta | None = None) -> datetime | None:
    return created_at + ttl if ttl is not None else None
