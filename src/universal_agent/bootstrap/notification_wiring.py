"""通知体系装配（组合根，RANK 8）：只做依赖装配与生命周期接线。

业务实现已全部归位到 `universal_agent.notification`：

- 通知构造/事件映射 → `notification.adapters`；
- 通知态回写/任务补偿 → `notification.recovery`；
- 渠道实现 → `notification.channels`；
- 业务 HTTP 路由 → `notification.routes`。

本模块保留 `build_notification_service()` 作为唯一装配入口；其余 emit_* 名称
仅作向后兼容再导出（这些是可被外部调用方/测试引用的公开辅助函数）。
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from universal_agent.agent.runtime_events import NoticeRaised
from universal_agent.notification.adapters import (
    EVENT_NOTIFICATION,
    build_approval_event_handler,
    build_proactive_decision_handler,
    emit_approval_notice,
    emit_proactive_notice,
    emit_security_notice,
    emit_task_notice,
    install_bridge,
)
from universal_agent.notification.channels import CallbackChannel
from universal_agent.notification.recovery import (
    mirror_task_notify_state,
    recover_task_notifications,
)
from universal_agent.notification.service import (
    NotificationService,
    notify_phase_from_notification,
)
from universal_agent.notification.store import NotificationStore


class _InAppNotice(NoticeRaised):
    # 仅供 SSE 出队时重新核对通知原件；不改变客户端的 text/source 帧协议。
    note_id: str = Field(exclude=True)


def build_notification_service(
    data_dir: Any,
    notice_bus: Any,
    *,
    clock: Any = None,
    extra_channels: list[Any] | None = None,
) -> NotificationService:
    """创建统一通知服务并接好渠道 + 桥接既有产出点。

    返回的服务由调用方挂到 Runtime，并在启动时 `await service.recover()`。
    桌面/第三方渠道由调用方注入，bootstrap 不直接依赖 interfaces。
    """
    store = NotificationStore(data_dir)
    service = NotificationService(store, clock=clock.now if clock else None)

    # 应用内实时通道：只投递脱敏后的内容，trusted=True 仅给本应用内桥接。
    async def deliver_realtime(note: Any, content: str) -> Any:
        from universal_agent.notification.service import DeliveryOutcome

        try:
            await notice_bus.emit(
                EVENT_NOTIFICATION,
                _InAppNotice(
                    note_id=note.id,
                    text=content,
                    source=f"unified_notification:{note.source.value}",
                ),
            )
            return DeliveryOutcome(accepted=True, confirmed=False, detail="notice_bus relay")
        except Exception as exc:  # 渠道异常隔离
            return DeliveryOutcome(accepted=False, error=f"notice_bus: {type(exc).__name__}: {exc}")

    service.register_channel(
        CallbackChannel("inapp", deliver_realtime, supports_confirmation=False, trusted=True)
    )
    for channel in extra_channels or []:
        service.register_channel(channel)
    install_bridge(service, notice_bus)
    return service


__all__ = [
    "EVENT_NOTIFICATION",
    "build_approval_event_handler",
    "build_notification_service",
    "build_proactive_decision_handler",
    "emit_approval_notice",
    "emit_proactive_notice",
    "emit_security_notice",
    "emit_task_notice",
    "install_bridge",
    "mirror_task_notify_state",
    "notify_phase_from_notification",
    "recover_task_notifications",
]
