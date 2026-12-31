"""长期关注任务的本机控制面；设备沿用统一任务镜像的对象授权。"""

from __future__ import annotations

import logging
from typing import Any, cast

from fastapi import Depends, FastAPI, HTTPException, Request

from universal_agent.heartbeat.contracts import HeartbeatScheduleMode, ResourcePolicy, ScheduleOwner
from universal_agent.heartbeat.service import HeartbeatError
from universal_agent.interfaces.api.auth import ObjectAccess
from universal_agent.interfaces.api.product_support import ApiDeps
from universal_agent.interfaces.api.requests import (
    HeartbeatAction,
    HeartbeatAutonomy,
    HeartbeatTaskCreate,
    HeartbeatTaskPatch,
)
from universal_agent.interfaces.api.support import (
    _heartbeat_enum,
    _heartbeat_http_error,
    _parse_api_time,
    _parse_heartbeat_budget,
    _parse_heartbeat_notification,
    _require_loopback_client,
)
from universal_agent.kernel.task import TaskActor, TaskSource
from universal_agent.security.service import BindingUnavailable
from universal_agent.task.rounds import control_heartbeat_unified_task
from universal_agent.task.service import TaskManagementError


def register_heartbeat_routes(api: FastAPI, deps: ApiDeps, objects: ObjectAccess) -> None:
    get_runtime = deps.get_runtime

    def get_heartbeat() -> Any:
        heartbeat = getattr(get_runtime(), "heartbeat", None)
        if heartbeat is None:
            raise HTTPException(
                status_code=503,
                detail={"code": "heartbeat_unavailable", "message": "heartbeat is not configured"},
            )
        return heartbeat

    local = [Depends(_require_loopback_client)]

    @api.get("/heartbeat/status", dependencies=local)
    async def heartbeat_status(request: Request) -> dict[str, Any]:
        """心跳运行状态：开关、配置、任务计数、在途检查数。"""
        hb = get_heartbeat()
        summary = cast(dict[str, Any], hb.status())
        if not getattr(request.state, "ua_control", False):
            counts = dict.fromkeys(summary["tasks"], 0)
            for task in hb.list_tasks():
                if objects.heartbeat_visible(request, task.task_id):
                    counts[task.status.value] = counts.get(task.status.value, 0) + 1
            summary["tasks"] = counts
        return summary

    @api.get("/heartbeat/tasks", dependencies=local)
    async def heartbeat_list_tasks(
        request: Request, status: str | None = None
    ) -> list[dict[str, Any]]:
        """任务列表（含调度、授权范围、预算消耗、最近历史与修改记录）。"""
        hb = get_heartbeat()
        items: list[dict[str, Any]] = []
        for task in hb.list_tasks():
            if status is not None and task.status.value != status:
                continue
            if not objects.heartbeat_visible(request, task.task_id):
                continue
            detail = hb.describe_task(task.task_id)
            if detail is not None:
                items.append(cast(dict[str, Any], detail))
        return items

    @api.post("/heartbeat/tasks", status_code=201, dependencies=local)
    async def heartbeat_create_task(payload: HeartbeatTaskCreate) -> dict[str, Any]:
        """用户创建长期关注任务：目标/授权方向/调度模式/预算/通知偏好。"""
        hb = get_heartbeat()
        try:
            mode = (
                _heartbeat_enum(HeartbeatScheduleMode, payload.schedule_mode, field="schedule_mode")
                if payload.schedule_mode is not None
                else HeartbeatScheduleMode.AGENT
            )
            policy = (
                _heartbeat_enum(ResourcePolicy, payload.resource_policy, field="resource_policy")
                if payload.resource_policy is not None
                else None
            )
            budget = _parse_heartbeat_budget(payload.budget) if payload.budget is not None else None
            notification = (
                _parse_heartbeat_notification(payload.notification)
                if payload.notification is not None
                else None
            )
            next_at = _parse_api_time(payload.next_check_at) if payload.next_check_at else None
            task = await hb.create_task(
                title=payload.title,
                objective=payload.objective,
                exploration_directions=payload.exploration_directions,
                authorization_ref=payload.authorization_ref,
                scope=payload.scope,
                schedule_mode=mode,
                interval_seconds=payload.interval_seconds,
                next_check_at=next_at,
                resource_policy=policy,
                priority=payload.priority,
                budget=budget,
                notification=notification,
                actor="user",
            )
        except HeartbeatError as exc:
            raise _heartbeat_http_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail={"code": "invalid_request", "message": str(exc)}
            ) from exc
        # 用户明确创建的长期关注任务同时登记为统一任务，后续暂停/取消/恢复共享同一控制面。
        rt = get_runtime()
        new_mirror_id: str | None = None
        try:
            unified, created = rt.unified_tasks.ensure_triggered(
                f"u-{task.task_id}",
                TaskSource.SCHEDULE,
                f"heartbeat:{task.task_id}",
                name=task.title,
                objective=task.objective,
                authorization_ref=task.authorization_ref,
                actor=TaskActor.SYSTEM,
            )
            if not created:
                # 已存在同触发键时绝不修改旧镜像或把旧数据补领到当前身份。
                raise BindingUnavailable
            new_mirror_id = unified.id
            rt.unified_tasks.ensure_heartbeat_link(unified.id, task.task_id)
            if not unified.links.primary_session_id:
                await rt.authorization.bind_created(task_id=unified.id)
        except (OSError, TaskManagementError, BindingUnavailable):
            # 原任务已落盘。仅暂停刚创建的任务，不删除历史、不重放创建、不认领旧镜像。
            try:
                await hb.pause_task(task.task_id, actor="system", reason="binding_uncertain")
            except Exception:
                logging.getLogger(__name__).error(
                    "heartbeat pause unconfirmed after binding failure"
                )
            # 关联写失败时 find_by_heartbeat 仍可能查不到，只按本次创建收据暂停。
            if new_mirror_id is not None:
                try:
                    rt.unified_tasks.pause(
                        new_mirror_id, actor=TaskActor.SYSTEM, reason="binding_uncertain"
                    )
                except (OSError, TaskManagementError):
                    logging.getLogger(__name__).error(
                        "task mirror pause unconfirmed after binding failure"
                    )
            raise BindingUnavailable from None
        return cast(dict[str, Any], hb.describe_task(task.task_id))

    @api.get("/heartbeat/tasks/{task_id}", dependencies=local)
    async def heartbeat_get_task(task_id: str) -> dict[str, Any]:
        """任务详情：授权范围、调度与归属、上次/下次执行、预算消耗、历史、修改记录。"""
        detail = get_heartbeat().describe_task(task_id)
        if detail is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "task_not_found", "message": f"unknown heartbeat task {task_id!r}"},
            )
        return cast(dict[str, Any], detail)

    @api.patch("/heartbeat/tasks/{task_id}", dependencies=local)
    async def heartbeat_patch_task(task_id: str, payload: HeartbeatTaskPatch) -> dict[str, Any]:
        """用户修改任务配置或调度时间：用户手动设置优先，Agent 不得覆盖。"""
        hb = get_heartbeat()
        kwargs: dict[str, Any] = {
            "actor": "user",
            "reason": (payload.reason or "user_update")[:200],
        }
        try:
            fields = payload.model_fields_set - {"reason"}
            for name in sorted(fields):
                value = getattr(payload, name)
                if name == "budget":
                    kwargs["budget"] = _parse_heartbeat_budget(value)
                elif name == "notification":
                    kwargs["notification"] = _parse_heartbeat_notification(value)
                elif name == "next_check_at":
                    kwargs["next_check_at"] = (
                        _parse_api_time(value) if isinstance(value, str) else None
                    )
                elif name == "schedule_mode":
                    if value is None:
                        raise HeartbeatError(
                            "invalid_schedule_mode", "schedule_mode cannot be null"
                        )
                    kwargs[name] = _heartbeat_enum(HeartbeatScheduleMode, value, field=name)
                elif name == "resource_policy":
                    kwargs[name] = (
                        None
                        if value is None
                        else _heartbeat_enum(ResourcePolicy, value, field=name)
                    )
                elif name == "schedule_owner":
                    if value is None:
                        raise HeartbeatError(
                            "invalid_schedule_owner", "schedule_owner cannot be null"
                        )
                    kwargs[name] = _heartbeat_enum(ScheduleOwner, value, field=name)
                elif name in ("title", "objective", "priority", "exploration_directions"):
                    if value is None:
                        raise HeartbeatError(f"invalid_{name}", f"{name} cannot be null")
                    kwargs[name] = value
                elif name == "agent_schedule_allowed":
                    if not isinstance(value, bool):
                        raise HeartbeatError(
                            "invalid_agent_schedule_allowed", "agent_schedule_allowed must be bool"
                        )
                    kwargs[name] = value
                elif name in ("interval_seconds", "authorization_ref"):
                    kwargs[name] = value
            task = await hb.update_task(task_id, **kwargs)
        except HeartbeatError as exc:
            raise _heartbeat_http_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail={"code": "invalid_request", "message": str(exc)}
            ) from exc
        return cast(dict[str, Any], hb.describe_task(task.task_id))

    async def change_status(task_id: str, action: str, reason: str) -> dict[str, Any]:
        hb = get_heartbeat()
        operation = {"pause": hb.pause_task, "resume": hb.resume_task, "cancel": hb.cancel_task}[
            action
        ]
        try:
            task = await operation(task_id, actor="user", reason=reason)
        except HeartbeatError as exc:
            raise _heartbeat_http_error(exc) from exc
        await control_heartbeat_unified_task(get_runtime(), task_id, action, reason=reason)
        return cast(dict[str, Any], hb.describe_task(task.task_id))

    @api.post("/heartbeat/tasks/{task_id}/pause", dependencies=local)
    async def heartbeat_pause_task(
        task_id: str, payload: HeartbeatAction | None = None
    ) -> dict[str, Any]:
        reason = ((payload.reason if payload is not None else None) or "user_paused")[:200]
        return await change_status(task_id, "pause", reason)

    @api.post("/heartbeat/tasks/{task_id}/resume", dependencies=local)
    async def heartbeat_resume_task(
        task_id: str, payload: HeartbeatAction | None = None
    ) -> dict[str, Any]:
        reason = ((payload.reason if payload is not None else None) or "user_resumed")[:200]
        return await change_status(task_id, "resume", reason)

    @api.post("/heartbeat/tasks/{task_id}/cancel", dependencies=local)
    async def heartbeat_cancel_task(
        task_id: str, payload: HeartbeatAction | None = None
    ) -> dict[str, Any]:
        reason = ((payload.reason if payload is not None else None) or "user_cancelled")[:200]
        return await change_status(task_id, "cancel", reason)

    @api.post("/heartbeat/tasks/{task_id}/run-now", dependencies=local)
    async def heartbeat_run_now(task_id: str) -> dict[str, Any]:
        """立即执行一次检查（仍受预算/并发/授权门禁，不改变既定下一次调度）。"""
        hb = get_heartbeat()
        try:
            record = await hb.run_now(task_id, actor="user")
        except HeartbeatError as exc:
            raise _heartbeat_http_error(exc) from exc
        return {
            "check": record.model_dump(mode="json"),
            "task": hb.describe_task(task_id),
        }

    @api.post("/heartbeat/tasks/{task_id}/autonomy", dependencies=local)
    async def heartbeat_set_autonomy(task_id: str, payload: HeartbeatAutonomy) -> dict[str, Any]:
        """开关该任务的 Agent 自主调度（关闭后 Agent 不能自主预约下一次检查）。"""
        hb = get_heartbeat()
        reason = (
            payload.reason
            or ("user_enable_autonomy" if payload.enabled else "user_disable_autonomy")
        )[:200]
        try:
            task = await hb.update_task(
                task_id,
                agent_schedule_allowed=payload.enabled,
                actor="user",
                reason=reason,
            )
        except HeartbeatError as exc:
            raise _heartbeat_http_error(exc) from exc
        return cast(dict[str, Any], hb.describe_task(task.task_id))
