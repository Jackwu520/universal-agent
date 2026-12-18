"""通知渠道适配器（TASK-09 §8）设备相关部分。

- `CallbackChannel`：通用桥接渠道，从 platform 层 re-export（应用内/本地实时/第三方渠道）。
- `DesktopChannel`：PC 桌面通知适配器。无图形环境时显式标记 `headless=True`，
  投递走测试替身（只记录，不假装桌面弹窗成功）；真实桌面由回调注入实际弹窗能力。
- `LoggingChannel`：可观测渠道（默认不启用）。

第三方渠道（手机/平板/ESP32/邮件/Webhook/第三方通信软件/动漫人物界面）通过
`CallbackChannel` + 配置注入即可接入；只拿 `render_for` 脱敏后的内容。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from universal_agent.platform.infrastructure.notifications.channels import CallbackChannel
from universal_agent.platform.infrastructure.notifications.contracts import Notification
from universal_agent.platform.infrastructure.notifications.service import (
    DeliveryOutcome,
    NotificationChannel,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class DesktopCapability:
    """桌面通知能力声明。headless=True 时只有测试替身，不宣称真实弹窗。"""

    headless: bool
    show_fn: Callable[[str, str], Coroutine[Any, Any, DeliveryOutcome]] | None = None


class DesktopChannel(NotificationChannel):
    """PC 桌面通知适配器。无图形环境时明确区分真实验证与测试替身。"""

    def __init__(self, capability: DesktopCapability) -> None:
        self._capability = capability

    @property
    def name(self) -> str:
        return "desktop"

    def supports_confirmation(self) -> bool:
        return False

    @property
    def headless(self) -> bool:
        return self._capability.headless

    async def deliver(self, notification: Notification, content: str) -> DeliveryOutcome:
        if self._capability.headless or self._capability.show_fn is None:
            _LOGGER.info(
                "[desktop:headless] notification %s: %s", notification.id, notification.title
            )
            return DeliveryOutcome(accepted=True, confirmed=False, detail="headless test double")
        return await self._capability.show_fn(notification.title, content)


class LoggingChannel(NotificationChannel):
    """日志渠道：默认不启用，用于可观测性与测试。"""

    @property
    def name(self) -> str:
        return "log"

    def supports_confirmation(self) -> bool:
        return False

    async def deliver(self, notification: Notification, content: str) -> DeliveryOutcome:
        _LOGGER.info(
            "[notification] %s %s: %s", notification.priority.name, notification.title, content
        )
        return DeliveryOutcome(accepted=True, confirmed=False, detail="logged")


__all__ = ["CallbackChannel", "DesktopCapability", "DesktopChannel", "LoggingChannel"]
