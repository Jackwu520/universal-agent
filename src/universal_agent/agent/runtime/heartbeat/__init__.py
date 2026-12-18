"""Heartbeat（TASK-06）：周期性主动认知检查的最小实现。

职责边界：
- 任务/检查历史/配置变更/用量与通知门禁持久化由 `HeartbeatStore` 负责；
- 调度仍复用 `UnifiedScheduler`（`ScheduleKind.HEARTBEAT` + 版本化一次性定义），
  不另建定时器；模型唤醒与工具执行由既有 Agent 会话宿主承担，本包不直接执行
  外部副作用（无审批绕过通道）；
- 用户授权边界（目标/探索方向/预算/调度归属）由 `HeartbeatService` 权威校验，
  模型输出只作候选。
"""

from __future__ import annotations

from universal_agent.agent.runtime.heartbeat.contracts import (
    CheckOutcome,
    CheckRecord,
    CheckStatus,
    HeartbeatBudget,
    HeartbeatChange,
    HeartbeatCheckRequest,
    HeartbeatConfig,
    HeartbeatConfigError,
    HeartbeatNotificationPref,
    HeartbeatReportDraft,
    HeartbeatRunResult,
    HeartbeatScheduleMode,
    HeartbeatTask,
    HeartbeatTaskStatus,
    NotificationGateState,
    ResourcePolicy,
    ScheduleOwner,
    TaskUsageState,
    new_change_id,
    new_check_id,
    new_task_id,
    utc_now,
)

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
