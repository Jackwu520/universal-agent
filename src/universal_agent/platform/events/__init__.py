"""事件子系统的归属地：外部事件契约、规则求值、持久化与触发服务（TASK-04）。

四类事件职责严格区分，不共用同一份语义：

- **Kernel Event**（`agent/kernel/events/bus.py` 的 `TypedEventBus`）：进程内通用事件
  分发与异常隔离，`on`/`emit`/`failures`；不是持久化权威，不能替代事件/触发记录。
- **Runtime Event**（`agent/runtime/state/events.py`）：Agent 执行过程观测。
- **Session Event**（`agent/context/session/events.py`）：会话事实与恢复来源。
- **External Event**（本包 `contracts.ExternalEvent`）：外部环境变化。经
  `EventTriggerService.publish` 校验后持久化到 `EventStore`，再在进程内总线上以
  `EVENT_EXTERNAL` 通知；规则匹配产出 TASK-03 统一 `TriggerRecord`（`origin=event`），
  与时间调度共享同一身份/状态/幂等/恢复契约与下游派发契约。

分层说明：本包位于 `platform/events`（RANK 3），复用 `platform/infrastructure` 的
统一触发契约与存储（`TriggerRecord` / `SchedulerStore`），避免为事件触发重造一套
触发状态机与幂等机制；这条同层依赖已在 `tests/architecture/test_layering.py` 的
`BACK_EDGES` 登记并写明理由。
"""

from __future__ import annotations

from universal_agent.platform.events.contracts import (
    EVENT_EXTERNAL,
    Condition,
    EventPublisher,
    ExternalEvent,
    PublishResult,
    PublishStatus,
    RateLimit,
    RuleStatus,
    TriggerRule,
    evaluate_condition,
    event_content_hash,
    rule_matches_event,
)
from universal_agent.platform.events.service import EventTriggerService
from universal_agent.platform.events.store import (
    EventConflictError,
    EventLifecycleStatus,
    EventQueueFullError,
    EventStateError,
    EventStore,
    StoredEvent,
)

__all__ = [
    "EVENT_EXTERNAL",
    "Condition",
    "EventConflictError",
    "EventLifecycleStatus",
    "EventPublisher",
    "EventQueueFullError",
    "EventStateError",
    "EventStore",
    "EventTriggerService",
    "ExternalEvent",
    "PublishResult",
    "PublishStatus",
    "RateLimit",
    "RuleStatus",
    "StoredEvent",
    "TriggerRule",
    "evaluate_condition",
    "event_content_hash",
    "rule_matches_event",
]
