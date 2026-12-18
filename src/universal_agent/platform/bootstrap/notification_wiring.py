"""TASK-09 通知体系装配：把统一通知服务接入 Runtime 与既有 notice_bus。

职责（组合根，RANK 8）：
1. 创建 `NotificationStore` + `NotificationService`，挂到 Runtime。
2. 注册应用内渠道：把统一通知桥接回 `notice_bus`，复用既有 `/notices` SSE 通道，
   前端无需改造即可收到统一通知。用 `source="unified_notification"` 标记避免被
   下面的桥接器再次处理（防循环）。
3. 订阅既有 `EVENT_NOTICE` 产出点（reminder/heartbeat/task/command），把它们转成
   统一通知并持久化——一处接线覆盖多个来源，不重复建设产出链。
4. 提供审批/任务状态/系统事件的显式产出辅助函数（这些来源当前不发 notice）。

注意力不重复计数：既有产出方（Heartbeat/Proactive）已完成 dnd/cooldown/daily_limit，
桥接时把 notice 载荷里的判定信息透传到 `attention` 字段；统一层只做同类冷却/去重/聚合。
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.runtime.state.events import EVENT_NOTICE, NoticeRaised
from universal_agent.platform.infrastructure.notifications.channels import CallbackChannel
from universal_agent.platform.infrastructure.notifications.contracts import (
    NoticeAction,
    NoticePriority,
    NoticeSource,
    NoticeType,
    Sensitivity,
)
from universal_agent.platform.infrastructure.notifications.service import (
    DeliveryOutcome,
    NoticeRequest,
    NotificationService,
)
from universal_agent.platform.infrastructure.notifications.store import NotificationStore
from universal_agent.platform.infrastructure.scheduler.contracts import ReminderNotice

_LOGGER = logging.getLogger(__name__)

_UNIFIED_MARK = "unified_notification"
# 统一通知专用实时事件：复用 TypedEventBus + SSE 机制，但不污染既有 agent/notice
# 事件流（UA-1/UA-2 的现有订阅者只认 agent/notice，不能因为新增通知而重复计数）。
EVENT_NOTIFICATION = "agent/notification"


def build_notification_service(
    data_dir: Any,
    notice_bus: TypedEventBus,
    *,
    clock: Any = None,
    extra_channels: list[Any] | None = None,
) -> NotificationService:
    """创建统一通知服务并接好渠道 + 桥接既有产出点。

    参数 data_dir 为 Path；clock 为 kernel Clock（提供 now()）。
    `extra_channels` 由调用方注入（如 interfaces 层的 DesktopChannel / 第三方渠道），
    bootstrap 不直接依赖 interfaces，保持分层干净。
    返回的服务需由调用方挂到 Runtime 并在启动时 `await service.recover()`。
    """
    store = NotificationStore(data_dir)
    service = NotificationService(store, clock=clock.now if clock else None)

    # 应用内 / 本地实时通道：复用 TypedEventBus，但走专用 EVENT_NOTIFICATION；
    # 前端用 /notifications/stream 订阅，既有 agent/notice 的订阅者不受影响。
    async def deliver_realtime(note: Any, content: str) -> DeliveryOutcome:
        # 既有 notice_bus 产出点已经把原通知发到 SSE；统一层只持久化，不再回投，
        # 否则同一条提醒/心跳会在前端出现两次。显式来源（审批/任务/主动认知/安全）
        # 仍通过这里复用既有 SSE 通道。
        try:
            await notice_bus.emit(
                EVENT_NOTIFICATION,
                NoticeRaised(text=content, source=f"{_UNIFIED_MARK}:{note.source.value}"),
            )
            return DeliveryOutcome(accepted=True, confirmed=False, detail="notice_bus relay")
        except Exception as exc:  # 渠道异常隔离
            return DeliveryOutcome(accepted=False, error=f"notice_bus: {type(exc).__name__}: {exc}")

    service.register_channel(
        CallbackChannel("inapp", deliver_realtime, supports_confirmation=False, trusted=True)
    )
    for channel in extra_channels or []:
        service.register_channel(channel)

    # 桥接既有产出点：notice_bus 的 EVENT_NOTICE → 统一通知（先持久化）。
    # 跳过自己桥接回的通知（source 带 _UNIFIED_MARK），防止循环。
    async def bridge(payload: Any) -> None:
        if isinstance(payload, NoticeRaised):
            if payload.source.startswith(_UNIFIED_MARK):
                return
            source = _source_from_legacy(payload.source)
            title = payload.source
            body = payload.text
            event_id = None
            discriminator = None
            bridge_name = payload.source
        elif isinstance(payload, ReminderNotice):
            # 到点提醒走 ReminderNotice（不是 NoticeRaised），必须用 fire_key 做稳定去重。
            source = NoticeSource.REMINDER
            title = "定时提醒"
            body = payload.text
            event_id = payload.trigger_id
            discriminator = payload.fire_key
            bridge_name = "reminder"
        else:
            return
        try:
            await service.raise_notice(
                NoticeRequest(
                    source=source,
                    type=_type_from_source(source),
                    title=title,
                    body=body,
                    priority=_priority_from_source(source),
                    sensitivity=Sensitivity.INTERNAL,
                    channels=["inapp"],
                    event_id=event_id,
                    discriminator=discriminator,
                    attention={"status": "emitted", "bridge": bridge_name},
                )
            )
        except Exception:
            _LOGGER.exception("bridge notice to unified notification failed")

    notice_bus.on(EVENT_NOTICE, bridge)
    return service


def _source_from_legacy(legacy_source: str) -> NoticeSource:
    mapping = {
        "command": NoticeSource.SYSTEM,
        "heartbeat": NoticeSource.HEARTBEAT,
        "task": NoticeSource.TASK,
        "reminder": NoticeSource.REMINDER,
    }
    return mapping.get(legacy_source, NoticeSource.SYSTEM)


def _type_from_source(source: NoticeSource) -> NoticeType:
    return {
        NoticeSource.REMINDER: NoticeType.REMINDER_DUE,
        NoticeSource.HEARTBEAT: NoticeType.HEARTBEAT_FINDING,
        NoticeSource.TASK: NoticeType.TASK_COMPLETED,
        NoticeSource.PROACTIVE: NoticeType.PROACTIVE_SUGGESTION,
        NoticeSource.APPROVAL: NoticeType.APPROVAL_REQUESTED,
        NoticeSource.SYSTEM: NoticeType.SYSTEM_ERROR,
        NoticeSource.DIGEST: NoticeType.DAILY_DIGEST,
    }[source]


def _priority_from_source(source: NoticeSource) -> NoticePriority:
    return {
        NoticeSource.APPROVAL: NoticePriority.P1,
        NoticeSource.SYSTEM: NoticePriority.P2,
        NoticeSource.HEARTBEAT: NoticePriority.P2,
        NoticeSource.TASK: NoticePriority.P2,
        NoticeSource.REMINDER: NoticePriority.P2,
        NoticeSource.PROACTIVE: NoticePriority.P3,
        NoticeSource.DIGEST: NoticePriority.P3,
    }[source]


# —— 显式产出点（这些来源当前不发 notice，需要主动产出） ——


async def emit_approval_notice(
    service: NotificationService,
    *,
    approval_id: str,
    session_id: str | None,
    task_id: str | None,
    title: str,
    body: str,
    type_: NoticeType = NoticeType.APPROVAL_REQUESTED,
    ttl: timedelta | None = None,
) -> None:
    """后台审批请求/状态变化 → 持久化通知（P1，待审批走可信入口）。"""
    await service.raise_notice(
        NoticeRequest(
            source=NoticeSource.APPROVAL,
            type=type_,
            title=title,
            body=body,
            priority=NoticePriority.P1,
            approval_id=approval_id,
            session_id=session_id,
            task_id=task_id,
            sensitivity=Sensitivity.INTERNAL,
            channels=["inapp"],
            actions=[NoticeAction.OPEN_APPROVAL, NoticeAction.VIEW_TASK],
            ttl=ttl,
            attention={"status": "emitted", "source": "approval"},
        )
    )


async def emit_task_notice(
    service: NotificationService,
    *,
    task_id: str,
    session_id: str | None,
    type_: NoticeType,
    title: str,
    body: str,
    priority: NoticePriority = NoticePriority.P2,
) -> None:
    """统一任务完成/失败/阻塞 → 持久化通知。"""
    await service.raise_notice(
        NoticeRequest(
            source=NoticeSource.TASK,
            type=type_,
            title=title,
            body=body,
            priority=priority,
            task_id=task_id,
            session_id=session_id,
            channels=["inapp"],
            actions=[NoticeAction.VIEW_TASK, NoticeAction.CONTINUE_TASK],
            attention={"status": "emitted", "source": "unified_task"},
        )
    )


async def emit_proactive_notice(
    service: NotificationService,
    *,
    decision_id: str,
    decision: str,
    priority: NoticePriority,
    type_: NoticeType,
    title: str,
    body: str,
    cooldown_key: str | None = None,
    counted_by_producer: bool = True,
) -> None:
    """主动认知决策 → 统一通知。

    产出侧已完成 dnd/cooldown/daily_limit 判定并计数，统一层只消费结果，不重复计数。
    """
    await service.raise_notice(
        NoticeRequest(
            source=NoticeSource.PROACTIVE,
            type=type_,
            title=title,
            body=body,
            priority=priority,
            event_id=decision_id,
            sensitivity=Sensitivity.INTERNAL,
            channels=["inapp"],
            actions=[NoticeAction.VIEW_TASK, NoticeAction.DISMISS],
            ttl=timedelta(days=30),
            attention={
                "status": "emitted",
                "source": "proactive",
                "decision": decision,
                "counted_by_producer": counted_by_producer,
                "cooldown_key": cooldown_key,
            },
        )
    )


async def emit_security_notice(
    service: NotificationService,
    *,
    title: str,
    body: str,
) -> None:
    """重要系统异常与安全事件 → P0 通知（唯一可突破免打扰类别）。"""
    await service.raise_notice(
        NoticeRequest(
            source=NoticeSource.SYSTEM,
            type=NoticeType.SECURITY_EVENT,
            title=title,
            body=body,
            priority=NoticePriority.P0,
            sensitivity=Sensitivity.SENSITIVE,
            channels=["inapp"],
            attention={"status": "emitted", "source": "security", "urgent": True},
        )
    )
