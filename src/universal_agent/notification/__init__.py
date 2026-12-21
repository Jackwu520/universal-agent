"""通知功能域：统一通知契约、持久化、策略、投递、适配与业务路由。

本目录是通知能力的唯一业务实现位置：

- `contracts.py`：通知数据契约与状态机（唯一权威数据结构）；
- `store.py`：`data_dir/notifications/` 下通知/渠道/偏好三份 JSON 的唯一读写者；
- `attention.py`：统一层注意力策略（尊重产出方判定，不重复计数）；
- `service.py`：通知生成、可靠投递、反馈、重试、恢复、汇总；
- `adapters.py`：外部业务事件 → 通知请求的映射（外部适配层）；
- `recovery.py`：通知态回写与任务通知补偿（只经公共接口访问任务）；
- `routes.py`：HTTP 业务路由（外部适配层，可依赖 FastAPI）；
- `channels/`：CallbackChannel / DesktopChannel / LoggingChannel 三个渠道实现。

核心模块只依赖 kernel 契约与 model 的 StrictModel，不依赖 FastAPI、CLI、
Desktop、Agent Loop 或 bootstrap 装配实现。
"""

from universal_agent.notification.contracts import (
    DeliveryAttempt,
    DeliveryState,
    NoticeAction,
    NoticePriority,
    NoticeSource,
    NoticeType,
    Notification,
    Sensitivity,
    UserFeedback,
    build_dedupe_key,
)
from universal_agent.notification.service import (
    DeliveryOutcome,
    NoticeRequest,
    NotificationChannel,
    NotificationService,
    notify_phase_from_notification,
)
from universal_agent.notification.store import (
    ChannelConfig,
    NotificationPreferences,
    NotificationStore,
)

__all__ = [
    "ChannelConfig",
    "DeliveryAttempt",
    "DeliveryOutcome",
    "DeliveryState",
    "NoticeAction",
    "NoticePriority",
    "NoticeRequest",
    "NoticeSource",
    "NoticeType",
    "Notification",
    "NotificationChannel",
    "NotificationPreferences",
    "NotificationService",
    "NotificationStore",
    "Sensitivity",
    "UserFeedback",
    "build_dedupe_key",
    "notify_phase_from_notification",
]
