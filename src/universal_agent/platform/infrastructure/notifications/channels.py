"""通用通知渠道桥接（platform 层，不依赖任何设备/上层实现）。

`CallbackChannel` 把投递动作交给注入的回调——应用内实时通道、第三方渠道都用它，
由 bootstrap 注入具体回调（如桥接 notice_bus / SSE）。渠道本身不知道内部系统，
也不接触管理凭据。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from universal_agent.platform.infrastructure.notifications.contracts import Notification
from universal_agent.platform.infrastructure.notifications.service import (
    DeliveryOutcome,
    NotificationChannel,
)


class CallbackChannel(NotificationChannel):
    """通用渠道：投递动作由注入回调执行。

    `deliver_fn(note, content) -> DeliveryOutcome` 由 bootstrap 注入。
    """

    def __init__(
        self,
        name: str,
        deliver_fn: Callable[[Notification, str], Awaitable[DeliveryOutcome]],
        *,
        supports_confirmation: bool = False,
        # 默认不可信：第三方渠道必须显式 trusted=True 才拿得到敏感正文。
        # 旧默认 True 会让按文档接入的渠道 fail-open 外泄 SENSITIVE 通知。
        trusted: bool = False,
    ) -> None:
        self._name = name
        self._deliver_fn = deliver_fn
        self._supports_confirmation = supports_confirmation
        self._trusted = trusted

    @property
    def name(self) -> str:
        return self._name

    def supports_confirmation(self) -> bool:
        return self._supports_confirmation

    async def deliver(self, notification: Notification, content: str) -> DeliveryOutcome:
        return await self._deliver_fn(notification, content)
