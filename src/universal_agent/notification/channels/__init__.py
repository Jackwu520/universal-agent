"""通知渠道适配器：统一渠道契约的三个现有实现。

- `CallbackChannel`：回调桥接（应用内实时 / 第三方渠道）；
- `DesktopChannel` + `DesktopCapability`：桌面适配器，无图形环境显式 headless；
- `LoggingChannel`：可观测渠道，默认不启用。

渠道实现只依赖 notification 契约，不接触任务/记忆/管理凭据；展示内容由
`NotificationService._render_for` 按渠道可信度脱敏后传入。
"""

from universal_agent.notification.channels.callback import CallbackChannel
from universal_agent.notification.channels.devices import (
    DesktopCapability,
    DesktopChannel,
    LoggingChannel,
)
from universal_agent.notification.channels.windows_toast import (
    build_desktop_channel,
    desktop_notify_enabled,
    show_windows_toast,
)

__all__ = [
    "CallbackChannel",
    "DesktopCapability",
    "DesktopChannel",
    "LoggingChannel",
    "build_desktop_channel",
    "desktop_notify_enabled",
    "show_windows_toast",
]
