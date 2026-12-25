"""通知域外部适配层：把其他业务域的事件映射成统一通知请求。

职责边界：
- 这里只做「事件 → NoticeRequest」的映射与投递，不改变产出域的业务状态；
- 不 import Agent Loop / bootstrap 装配实现；事件总线以公共契约注入；
- 产出方已完成的 dnd / cooldown / daily_limit 判定原样透传到 `attention`，
  统一层不重复计数（与 attention.py 的约定一致）。

既有 notice_bus 的事件名保持字符串契约，避免通知域反向依赖 runtime 包。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any, cast

from universal_agent.notification.contracts import (
    NoticeAction,
    NoticePriority,
    NoticeSource,
    NoticeType,
    Sensitivity,
)
from universal_agent.notification.service import NoticeRequest, NotificationService

_LOGGER = logging.getLogger(__name__)

# 与 agent/runtime_events.py 的 EVENT_NOTICE 保持一致的历史事件名（字符串契约）。
_NOTICE_EVENT = "agent/notice"
# 统一通知专用实时事件：复用 TypedEventBus + SSE，不污染既有 agent/notice 流。
EVENT_NOTIFICATION = "agent/notification"
_UNIFIED_MARK = "unified_notification"


def install_bridge(service: NotificationService, notice_bus: Any) -> Callable[[], None]:
    """订阅既有产出点事件并转成统一通知；返回取消订阅函数。

    适配对象按字段识别（NoticeRaised / ReminderNotice），不 import runtime 或
    scheduler 实现，避免通知域反向依赖其他业务域。
    """

    async def bridge(payload: Any) -> None:
        session_id: str | None = None
        # 提醒投递到全部已启用渠道（应用内 + 已注册的桌面 Toast 等）；其它产出点保持
        # 只走应用内，避免一次渠道策略调整波及审批/任务通知。
        channels: list[str] | None = None
        # ReminderNotice 按字段识别（reminder_id + fire_count + text），不 import scheduler。
        if hasattr(payload, "reminder_id") and hasattr(payload, "fire_count"):
            # 到点提醒用 fire_key 做稳定去重。
            source = NoticeSource.REMINDER
            title = "定时提醒"
            body = str(getattr(payload, "text", ""))
            event_id = getattr(payload, "trigger_id", None)
            discriminator = getattr(payload, "fire_key", None)
            bridge_name = "reminder"
            raw_session = getattr(payload, "session_id", None)
            if isinstance(raw_session, str) and raw_session.strip():
                session_id = raw_session.strip()
            channels = None  # None → 通知服务按当前启用的渠道投递
        else:
            text = getattr(payload, "text", None)
            raw_source = getattr(payload, "source", None)
            if text is None or raw_source is None:
                return
            raw_source = str(raw_source)
            if raw_source.startswith(_UNIFIED_MARK):
                return  # 自己桥接回的事件，防循环
            if raw_source == "task":
                # 任务终态由 emit_task_notice 以稳定 task_id 产出；legacy 只喂 SSE。
                return
            source = _source_from_legacy(raw_source)
            title = raw_source
            body = str(text)
            event_id = None
            discriminator = None
            bridge_name = raw_source
            channels = ["inapp"]
        try:
            await service.raise_notice(
                NoticeRequest(
                    source=source,
                    type=_type_from_source(source),
                    title=title,
                    body=body,
                    priority=_priority_from_source(source),
                    sensitivity=Sensitivity.INTERNAL,
                    channels=channels,
                    session_id=session_id,
                    event_id=event_id,
                    discriminator=discriminator,
                    attention={"status": "emitted", "bridge": bridge_name},
                )
            )
        except Exception:
            _LOGGER.exception("bridge notice to unified notification failed")

    return cast(Callable[[], None], notice_bus.on(_NOTICE_EVENT, bridge))


def _source_from_legacy(legacy_source: str) -> NoticeSource:
    mapping = {
        "command": NoticeSource.SYSTEM,
        "heartbeat": NoticeSource.HEARTBEAT,
        "task": NoticeSource.TASK,
        "reminder": NoticeSource.REMINDER,
        "agent": NoticeSource.AGENT,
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
        NoticeSource.AGENT: NoticeType.AGENT_NOTICE,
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
        NoticeSource.AGENT: NoticePriority.P2,
    }[source]


# —— 外部业务事件 → 通知（显式产出点） ——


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
    """审批请求/状态变化 → 持久化通知（P1，待审批走可信入口）。"""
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
    requirements_version: int | None = None,
    event_seq: int | None = None,
) -> Any | None:
    """统一任务完成/失败/阻塞 → 先持久化再投递；重复终态返回 None。"""
    return await service.raise_notice(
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
            requirements_version=requirements_version,
            event_seq=event_seq,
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
    """主动认知决策 → 通知；产出侧已完成判定与计数，这里不重复计数。"""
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


def build_approval_event_handler(notifier: NotificationService | None) -> Callable[..., Any]:
    """装配辅助：审批记录 → 通知事件回调（只映射，不改审批状态）。"""

    async def handler(record: Any, kind: str) -> None:
        if notifier is None:
            return
        type_map = {
            "requested": NoticeType.APPROVAL_REQUESTED,
            "approved": NoticeType.APPROVAL_APPROVED,
            "rejected": NoticeType.APPROVAL_REJECTED,
        }
        suffix = "请求" if kind == "requested" else ("已批准" if kind == "approved" else "已拒绝")
        await emit_approval_notice(
            notifier,
            approval_id=record.id,
            session_id=record.session_id,
            task_id=record.task_id,
            title=f"审批{kind}",
            body=f"工具 {record.tool} 的审批{suffix}",
            type_=type_map.get(kind, NoticeType.APPROVAL_REQUESTED),
        )

    return handler


def build_proactive_decision_handler(notifier: NotificationService | None) -> Callable[..., Any]:
    """装配辅助：主动认知决策 → 通知事件回调。"""

    async def handler(record: Any) -> None:
        if notifier is None or getattr(record.decision, "value", "") == "IGNORE":
            return
        decision_value = getattr(record.decision, "value", "")
        if decision_value == "ASK":
            notice_type = NoticeType.PROACTIVE_QUESTION
            priority = NoticePriority.P1
        else:
            notice_type = NoticeType.PROACTIVE_SUGGESTION
            priority_name = getattr(record.priority, "name", "P3")
            priority = NoticePriority[
                priority_name if priority_name in NoticePriority.__members__ else "P3"
            ]
        body = (record.suggestion or record.reason or "主动认知有一条新结果")[:2_000]
        await emit_proactive_notice(
            notifier,
            decision_id=record.decision_id,
            decision=decision_value,
            priority=priority,
            type_=notice_type,
            title=f"主动认知：{decision_value}",
            body=body,
            cooldown_key=getattr(record, "cooldown_key", None),
        )

    return handler


__all__ = [
    "EVENT_NOTIFICATION",
    "build_approval_event_handler",
    "build_proactive_decision_handler",
    "emit_approval_notice",
    "emit_proactive_notice",
    "emit_security_notice",
    "emit_task_notice",
    "install_bridge",
]
