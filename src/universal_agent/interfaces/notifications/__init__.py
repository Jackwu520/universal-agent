"""通知推送渠道适配器（TASK-09）。

- `CallbackChannel`：应用内通知中心 / 本地实时通道 / 第三方渠道的通用桥接，
  投递回调由 bootstrap 注入（复用既有 notice_bus / SSE，不重复建设实时通信）。
- `DesktopChannel`：PC 桌面通知适配器，无图形环境时显式标记 headless（测试替身）。
- `LoggingChannel`：可观测渠道。
"""

from universal_agent.interfaces.notifications.channels import (
    CallbackChannel,
    DesktopCapability,
    DesktopChannel,
    LoggingChannel,
)

__all__ = ["CallbackChannel", "DesktopCapability", "DesktopChannel", "LoggingChannel"]
