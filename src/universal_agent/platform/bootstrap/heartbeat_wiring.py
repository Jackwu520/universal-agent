"""Heartbeat 装配辅助：Settings → `HeartbeatConfig`、默认会话执行宿主与运行时接线。

分层位置：`platform/bootstrap`（最高坐标）同时看见配置、调度、会话与运行时服务。
`HeartbeatService` 本体不 import 装配层；本模块补齐「模型执行宿主」——复用既有
`Runtime.resume_session/new_session` 与 `Runtime.agent`（Agent 循环 + 工具执行器 +
Security 审批），不新开执行通道。

执行宿主边界：
- 每个长期关注任务绑定一个主会话（首次检查创建，之后 `resume_session` 复用）；
- 回合以 `developer` 消息（`source="driver"`，既有可信内部指令来源）落盘，并带
  `background=True`：沿用无人值守执行守卫，模型不能借助心跳绕过审批；
- 宿主返回 `busy` 时（同一会话已有执行者）服务按让位记录跳过，不并发写同一会话。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.exceptions.errors import ConfigError
from universal_agent.agent.kernel.types.cancel import CancelCause
from universal_agent.agent.runtime.heartbeat.contracts import (
    HeartbeatCheckRequest,
    HeartbeatConfig,
    HeartbeatRunResult,
    ResourcePolicy,
)
from universal_agent.agent.runtime.heartbeat.service import HeartbeatService
from universal_agent.agent.runtime.heartbeat.store import HeartbeatStore
from universal_agent.agent.runtime.task.driver import DRIVER_INBOX_SOURCE
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import Approver, PermissionMode
from universal_agent.security.policy.proactive import ProactiveAuthorizer

if TYPE_CHECKING:
    from universal_agent.platform.bootstrap.application import Runtime

_LOGGER = logging.getLogger(__name__)


def heartbeat_config_from_settings(settings: Settings) -> HeartbeatConfig:
    """把 Settings 的 `heartbeat_*` 字段转成不可变配置并做范围校验。"""
    try:
        return HeartbeatConfig(
            enabled=settings.heartbeat_enabled,
            min_interval_s=settings.heartbeat_min_interval_s,
            max_interval_s=settings.heartbeat_max_interval_s,
            default_interval_s=settings.heartbeat_default_interval_s,
            max_check_duration_s=settings.heartbeat_max_check_duration_s,
            max_tokens_per_check=settings.heartbeat_max_tokens_per_check,
            max_tokens_per_day=settings.heartbeat_max_tokens_per_day,
            max_checks_per_day=settings.heartbeat_max_checks_per_day,
            max_concurrent_checks=settings.heartbeat_max_concurrent_checks,
            resource_policy=ResourcePolicy(settings.heartbeat_resource_policy),
            max_history_per_task=settings.heartbeat_max_history_per_task,
            max_history=settings.heartbeat_max_history,
            max_changes_per_task=settings.heartbeat_max_changes_per_task,
            max_tasks=settings.heartbeat_max_tasks,
            notification_daily_limit=settings.heartbeat_notification_daily_limit,
            notification_cooldown_s=settings.heartbeat_notification_cooldown_s,
            dnd_start=settings.heartbeat_dnd_start,
            dnd_end=settings.heartbeat_dnd_end,
            timezone=settings.heartbeat_timezone,
        )
    except ValueError as exc:
        raise ConfigError(f"invalid heartbeat settings: {exc}") from exc


class RuntimeHeartbeatRunner:
    """默认执行宿主：复用 Runtime 的既有主会话与 Agent 循环跑一次检查回合。"""

    def __init__(
        self,
        runtime: Runtime,
        *,
        approver: Approver | None = None,
        permission: PermissionMode | None = None,
        locks: dict[str, asyncio.Lock] | None = None,
    ) -> None:
        self._runtime = runtime
        self._approver = approver
        self._permission = permission
        self._locks: dict[str, asyncio.Lock] = locks if locks is not None else {}

    async def run_check(self, request: HeartbeatCheckRequest) -> HeartbeatRunResult:
        rt = self._runtime
        created = False
        log = None
        session_id = request.session_id
        if session_id is None:
            log = await rt.new_session(title=f"心跳：{request.task_title}"[:80])
            session_id = str(log.session_id)
            created = True
            # 模型执行前立刻绑定主会话：超时/取消时宿主无法返回结果，否则任务侧
            # 仍为 session_id=None，下一次检查会再建第二个主会话。
            if request.session_binder is not None:
                try:
                    await request.session_binder(session_id)
                except Exception:
                    _LOGGER.exception(
                        "heartbeat session binding failed (task=%s session=%s)",
                        request.task_id,
                        session_id,
                    )
        lock = self._locks.setdefault(session_id, asyncio.Lock())
        if lock.locked():
            return HeartbeatRunResult(
                status="busy",
                session_id=session_id,
                session_created=created,
                detail="session_busy",
            )
        async with lock:
            if log is None:
                log = await rt.resume_session(session_id)
            bus = TypedEventBus()
            agent = rt.agent(
                log,
                approver=self._approver,
                permission=self._permission,
                bus=bus,
                background=True,
            )
            # 以既有可信内部指令来源（driver）落盘 developer 消息：与后台任务续跑同一
            # 信任口径，不新增来源白名单，也不把心跳指令伪装成用户消息。
            agent.send(request.prompt, source=DRIVER_INBOX_SOURCE)
            try:
                result = await agent.run_turn()
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    agent.cancel(CancelCause.DISPOSED, reason="heartbeat check cancelled")
                raise
            finally:
                with contextlib.suppress(Exception):
                    await log.flush(durable=True)
            if result is None:
                return HeartbeatRunResult(
                    status="busy",
                    session_id=session_id,
                    session_created=created,
                    detail="turn_not_started",
                )
            if result.error is not None and not result.text:
                return HeartbeatRunResult(
                    status="failed",
                    session_id=session_id,
                    session_created=created,
                    tokens_input=result.usage.input_tokens,
                    tokens_output=result.usage.output_tokens,
                    steps=result.steps,
                    detail=f"turn_error: {result.error}",
                )
            return HeartbeatRunResult(
                status="completed",
                text=result.text or "",
                tokens_input=result.usage.input_tokens,
                tokens_output=result.usage.output_tokens,
                steps=result.steps,
                session_id=session_id,
                session_created=created,
            )

    async def aclose(self) -> None:
        return None


def build_heartbeat_service(
    runtime: Runtime,
    *,
    runner: Any | None = None,
    interaction_probe: Any | None = None,
) -> HeartbeatService | None:
    """为 Runtime 构造并挂接 Heartbeat 服务（消费 HEARTBEAT / EVENT 触发）。"""
    settings = runtime.settings
    scheduler = runtime.scheduler
    if scheduler is None:
        return None
    config = heartbeat_config_from_settings(settings)
    store = HeartbeatStore(
        Path(settings.data_dir) / "heartbeat",
        clock=runtime.clock,
        max_history=config.max_history,
        max_history_per_task=config.max_history_per_task,
        max_changes_per_task=config.max_changes_per_task,
        max_tasks=config.max_tasks,
    )
    authorizer = ProactiveAuthorizer(settings.proactive_authorized_refs).is_authorized
    proactive = runtime.proactive
    fallback = proactive.consume if proactive is not None else None
    service = HeartbeatService(
        store,
        scheduler,
        config=config,
        clock=runtime.clock,
        notice_bus=runtime.notice_bus,
        # TASK-04：心跳与 API turn、后台驱动共用同一份会话锁字典，避免同一会话
        # 被两个入口并发写入（见 Runtime.session_locks）。runner 未注入时默认走这里。
        runner=runner or RuntimeHeartbeatRunner(runtime, locks=runtime.session_locks),
        scope="local",
        authorizer=authorizer,
        interaction_probe=interaction_probe,
        fallback_consumer=fallback,
        fallback_event_consumer=fallback,
    )
    service.attach(scheduler)
    return service


__all__ = [
    "RuntimeHeartbeatRunner",
    "build_heartbeat_service",
    "heartbeat_config_from_settings",
]
