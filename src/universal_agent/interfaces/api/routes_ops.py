"""FE-04 运行能力接口：通知历史、提醒、后台作业、运行时信息，以及 UA-2 增量能力。

设计边界：

- **通知历史**：进程内有界缓冲（`NoticeHistory`，不落盘、不是第二套通知存储）；可靠持久化
  投递由后端 TASK-09 提供，这里如实标注 `persistent: false`。
- **提醒 / 作业**：只暴露既有 `ReminderStore` 与 `ExecRegistry` 的真实能力。`JobManager`
  尚未装配进 Runtime，`/jobs` 如实标注 `managed_jobs_available: false`。
- **UA-2 增量**（心跳 / 统一调度 / 事件触发 / 主动服务 / 任务记忆 / 上下文诊断）：
  全部用特性探测接入（`getattr(runtime, "heartbeat" / "scheduler" / "proactive" / "events")`），
  路由模块顶层不 import 任何 main 上不存在的模块；相关能力缺失时返回
  503 `FEATURE_UNAVAILABLE`（带 `feature` 字段），供前端明确降级而不是假装可用。
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, ValidationError

from universal_agent.interfaces.api.product_support import (
    EVENT_SCHEDULE_CHANGED,
    ApiDeps,
    emit_product_event,
    error_bad_request,
    feature_unavailable,
    iso_now,
    require_loopback,
)
from universal_agent.interfaces.api.product_views import settings_with_budget
from universal_agent.platform.infrastructure.scheduler.reminders import ReminderKind

# 通知历史 / ack 的进程内上限已在 NoticeHistory 里约束（200 条）。
_MAX_PAGE = 200


# ———————————————————————————— 通用小工具 ————————————————————————————


def _parse_iso(raw: str, *, field: str, code: str) -> datetime:
    text = (raw or "").strip()
    if not text:
        raise error_bad_request(code, f"{field} 不能为空")
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise error_bad_request(code, f"{field} 必须是 ISO 8601 时间：{raw!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _lazy_module(name: str) -> Any | None:
    try:
        return importlib.import_module(name)
    except Exception:
        return None


def _enum_value(enum_cls: Any, raw: str, *, field: str) -> Any:
    try:
        return enum_cls(raw)
    except ValueError as exc:
        allowed = ", ".join(str(getattr(item, "value", item)) for item in enum_cls)
        raise error_bad_request("INVALID_QUERY", f"{field} 非法：{raw!r}；可选：{allowed}") from exc


def _offset(raw: str | None) -> int:
    if raw is None or raw == "":
        return 0
    try:
        value = int(raw)
    except ValueError as exc:
        raise error_bad_request("INVALID_CURSOR", "cursor 必须是整数偏移量") from exc
    if value < 0:
        raise error_bad_request("INVALID_CURSOR", "cursor 不能为负")
    return value


def _page(
    items: list[dict[str, Any]], *, limit: int, cursor: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    offset = _offset(cursor)
    page = items[offset : offset + limit]
    next_cursor = str(offset + limit) if offset + limit < len(items) else None
    return page, next_cursor


def _dump(model: Any) -> dict[str, Any]:
    if hasattr(model, "model_dump"):
        data: dict[str, Any] = model.model_dump(mode="json")
        return data
    return {"value": str(model)}


def _scalar_summary(data: dict[str, Any], *, keep_keys: tuple[str, ...] = ()) -> dict[str, Any]:
    """只保留标量与短字符串字段（用于诊断事件，绝不转发正文/提示词）。"""
    blocked = ("message", "content", "text", "prompt", "system", "arguments")
    result: dict[str, Any] = {}
    for key, value in data.items():
        if key in blocked:
            continue
        if key in keep_keys:
            result[key] = value
            continue
        if isinstance(value, (bool, int, float)) or value is None:
            result[key] = value
        elif isinstance(value, str) and len(value) <= 120:
            result[key] = value
        elif isinstance(value, dict):
            short: dict[str, Any] = {}
            for sub_key, sub_value in value.items():
                if isinstance(sub_value, (bool, int, float)) or sub_value is None:
                    short[str(sub_key)] = sub_value
                elif isinstance(sub_value, str) and len(sub_value) <= 120:
                    short[str(sub_key)] = sub_value
            result[key] = short
        elif isinstance(value, list):
            result[key] = [item for item in value if isinstance(item, (bool, int, float))][:20]
    return result


# ———————————————————————————— 请求模型 ————————————————————————————


class NoticeAckRequest(BaseModel):
    last_id: int | None = Field(default=None, ge=0)


class ReminderCreate(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    due_at: str = Field(min_length=1, max_length=64)
    kind: Literal["once", "recurring"] = "once"
    interval_seconds: float | None = Field(default=None, gt=0, le=366 * 24 * 3600)


class ReminderPatch(BaseModel):
    text: str | None = Field(default=None, max_length=500)
    due_at: str | None = Field(default=None, max_length=64)


class HeartbeatTaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    objective: str = Field(min_length=1, max_length=2_000)
    exploration_directions: list[str] = Field(default_factory=list)
    authorization_ref: str | None = None
    scope: str | None = None
    schedule_mode: str | None = None
    interval_seconds: float | None = None
    next_check_at: str | None = None
    resource_policy: str | None = None
    priority: str = "normal"
    budget: dict[str, Any] | None = None
    notification: dict[str, Any] | None = None


class HeartbeatTaskPatch(BaseModel):
    title: str | None = None
    objective: str | None = None
    exploration_directions: list[str] | None = None
    authorization_ref: str | None = None
    schedule_mode: str | None = None
    interval_seconds: float | None = None
    next_check_at: str | None = None
    resource_policy: str | None = None
    priority: str | None = None
    budget: dict[str, Any] | None = None
    notification: dict[str, Any] | None = None
    agent_schedule_allowed: bool | None = None
    schedule_owner: str | None = None
    reason: str | None = None


class HeartbeatAction(BaseModel):
    reason: str | None = None


class HeartbeatAutonomy(BaseModel):
    enabled: bool
    reason: str | None = None


class ActionNote(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


# ———————————————————————————— 注册入口 ————————————————————————————


def register_ops_routes(api: Any, deps: ApiDeps, *, exclude_prefixes: tuple[str, ...] = ()) -> None:
    state = deps.state
    router = APIRouter()

    # ——— 运行时能力画像：前端据此决定哪些功能可用、哪些降级展示 ———

    @router.get("/runtime/info")
    async def runtime_info() -> dict[str, Any]:
        rt = deps.get_runtime()
        hb = getattr(rt, "heartbeat", None)
        sched = getattr(rt, "scheduler", None)
        proactive = getattr(rt, "proactive", None)
        events = getattr(rt, "events", None)
        lifecycle = getattr(rt, "lifecycle", None)
        settings = rt.settings
        context_2_0 = bool(getattr(settings, "context_2_0", False))
        features = {
            "tasks": True,
            "approvals": True,
            "notices_push": True,
            "notices_history": True,
            "reminders": getattr(rt, "reminders", None) is not None,
            "memories": getattr(rt, "memory", None) is not None,
            "jobs": getattr(rt, "exec_jobs", None) is not None,
            "managed_jobs": False,
            "attachments": getattr(rt, "_attachments", None) is not None,
            # 这里表示的是"图片附件能走 SendMessage → ImageBlock 的多模态链路"，
            # 由附件装配决定；不承诺每个模型都支持视觉输入。
            "multimodal_send": getattr(rt, "_attachments", None) is not None,
            "subagents": True,
            "task_recovery": True,
            "event_replay": True,
            "heartbeat": hb is not None,
            "scheduler": sched is not None,
            "event_rules": events is not None,
            "proactive": proactive is not None,
            "task_memory": context_2_0,
            "context_2_0": context_2_0,
            "runtime_lifecycle": lifecycle is not None,
        }
        is_ua2 = any(item is not None for item in (hb, sched, proactive, events))
        runtime = getattr(state, "runtime", None)
        notice_bus = getattr(runtime, "notice_bus", None)
        return {
            "backend": "ua-2" if is_ua2 else "main",
            "features": features,
            "llm_budget": settings_with_budget(rt).get("llm_budget"),
            "workspace": str(getattr(settings, "workspace", "") or ""),
            "notice_bus": notice_bus is not None,
            "generated_at": iso_now(),
        }

    # ——— 通知历史（进程内，有界） ———

    @router.get("/notices/history")
    async def notices_history(
        since: int | None = Query(default=None, ge=0),
        limit: int = Query(default=50, ge=1, le=_MAX_PAGE),
    ) -> dict[str, Any]:
        history = state.notice_history
        items = history.items(since=since, limit=limit)
        ack_id = int(getattr(state, "notice_ack_id", 0) or 0)
        recent = history.items(limit=_MAX_PAGE)
        return {
            "items": items,
            "last_id": history.last_id(),
            "ack_id": ack_id,
            "unread": sum(1 for item in recent if int(item["id"]) > ack_id),
            "persistent": False,
            "note": "通知历史为服务进程内有界缓冲（重启即清空）；可靠持久化通知由后端 TASK-09 提供",
        }

    @router.post("/notices/ack")
    async def notices_ack(payload: NoticeAckRequest) -> dict[str, Any]:
        history = state.notice_history
        last_id = history.last_id()
        target = last_id if payload.last_id is None else min(payload.last_id, last_id)
        previous = int(getattr(state, "notice_ack_id", 0) or 0)
        current = max(previous, target)
        state.notice_ack_id = current
        unread = sum(1 for item in history.items(limit=_MAX_PAGE) if int(item["id"]) > current)
        return {"acked": current, "last_id": last_id, "unread": unread}

    # ——— R04：通知态四态诊断（只补通知，不重跑业务） ———

    @router.get("/notify-state/recovery-candidates")
    async def notify_state_recovery_candidates() -> dict[str, Any]:
        """列出 notify_state=SUBMITTED/FAILED 的任务，供重启补偿与人工核对。

        只读端点；补发由通知服务既有 recover()/process_retries() 与驱动启动补偿完成。
        """
        rt = deps.get_runtime()
        tasks = getattr(rt, "unified_tasks", None)
        if tasks is None:
            return {"items": [], "count": 0}
        pending = {"submitted", "sent", "pending", "failed", "delivery_unknown"}
        items = [
            {
                "task_id": task.id,
                "notify_state": str(task.notify_state or "none"),
                "session_id": task.links.primary_session_id,
            }
            for task in tasks.list_tasks()
            if str(task.notify_state or "").strip().lower() in pending
        ]
        return {"items": items, "count": len(items)}

    # ——— 后台作业（本进程 shell 句柄；非持久化） ———

    def _job_payload(handle: Any) -> dict[str, Any]:
        return {
            "id": handle.id,
            "command": handle.command,
            "cwd": handle.cwd,
            "pid": handle.pid,
            "status": handle.status,
            "running": bool(handle.running),
            "exit_code": handle.exit_code,
            "elapsed_s": round(float(handle.elapsed_s), 3),
            "duration_ms": handle.duration_ms,
            "stdout_size": handle.stdout_size,
            "stderr_size": handle.stderr_size,
        }

    @router.get("/jobs")
    async def list_jobs() -> dict[str, Any]:
        rt = deps.get_runtime()
        registry = getattr(rt, "exec_jobs", None)
        if registry is None:
            return {
                "items": [],
                "count": 0,
                "available": False,
                "persistent": False,
                "managed_jobs_available": False,
                "note": "当前装配没有执行注册表",
            }
        items = [_job_payload(handle) for handle in registry.list()]
        return {
            "items": items,
            "count": len(items),
            "available": True,
            "persistent": False,
            "managed_jobs_available": False,
            "note": (
                "仅暴露本进程 shell 执行句柄（ExecRegistry，不持久化、重启即清空）；"
                "JobManager 任务队列尚未装配进 Runtime（BACKEND_DEPENDENCY JOB-API-01）"
            ),
        }

    @router.post("/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="终止后台作业")
        rt = deps.get_runtime()
        registry = getattr(rt, "exec_jobs", None)
        if registry is None:
            raise feature_unavailable("jobs", "当前装配没有执行注册表")
        ok = await registry.kill(job_id)
        if not ok:
            raise HTTPException(
                status_code=404,
                detail={"code": "job_not_found", "message": f"没有找到作业 {job_id!r}"},
            )
        return {"cancelled": True, "job_id": job_id}

    # ——— 提醒（复用 ReminderStore / ReminderScheduler） ———

    def _reminder_store() -> Any:
        rt = deps.get_runtime()
        scheduler = getattr(rt, "reminders", None)
        if scheduler is None:
            raise feature_unavailable("reminders", "当前装配没有提醒服务")
        store = getattr(scheduler, "store", None)
        if store is None:
            raise feature_unavailable("reminders", "提醒服务缺少存储")
        return store

    @router.get("/reminders")
    async def list_reminders(include_done: bool = Query(default=False)) -> dict[str, Any]:
        store = _reminder_store()
        items = await asyncio.to_thread(store.all, include_done=include_done)
        return {
            "items": [item.to_json() for item in items],
            "count": len(items),
            "now": iso_now(),
            "persistent": True,
        }

    @router.post("/reminders", status_code=201)
    async def create_reminder(payload: ReminderCreate, request: Request) -> dict[str, Any]:
        require_loopback(request, what="创建提醒")
        store = _reminder_store()
        due_at = _parse_iso(payload.due_at, field="due_at", code="INVALID_DUE_AT")
        kind = ReminderKind(payload.kind)
        interval = (
            timedelta(seconds=payload.interval_seconds)
            if payload.interval_seconds is not None
            else None
        )
        try:
            reminder = await asyncio.to_thread(
                store.create, payload.text, due_at=due_at, kind=kind, interval=interval
            )
        except ValueError as exc:
            raise error_bad_request("REMINDER_INVALID", str(exc)) from exc
        data = reminder.to_json()
        emit_product_event(
            state,
            EVENT_SCHEDULE_CHANGED,
            {
                "kind": "reminder",
                "schedule_id": reminder.id,
                "status": "created",
                "message": f"已创建提醒：{reminder.text[:40]}",
            },
        )
        return {"reminder": data}

    @router.patch("/reminders/{reminder_id}")
    async def patch_reminder(
        reminder_id: str, payload: ReminderPatch, request: Request
    ) -> dict[str, Any]:
        require_loopback(request, what="修改提醒")
        store = _reminder_store()
        due_at = (
            _parse_iso(payload.due_at, field="due_at", code="INVALID_DUE_AT")
            if payload.due_at is not None
            else None
        )
        if payload.text is None and due_at is None:
            raise error_bad_request("REMINDER_INVALID", "没有要修改的字段")
        try:
            reminder = await asyncio.to_thread(
                store.update, reminder_id, text=payload.text, due_at=due_at
            )
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "reminder_not_found", "message": f"未知提醒 {reminder_id!r}"},
            ) from exc
        except ValueError as exc:
            raise error_bad_request("REMINDER_INVALID", str(exc)) from exc
        emit_product_event(
            state,
            EVENT_SCHEDULE_CHANGED,
            {
                "kind": "reminder",
                "schedule_id": reminder.id,
                "status": "updated",
                "message": f"已更新提醒：{reminder.text[:40]}",
            },
        )
        return {"reminder": reminder.to_json()}

    @router.delete("/reminders/{reminder_id}")
    async def delete_reminder(reminder_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="取消提醒")
        store = _reminder_store()
        ok = await asyncio.to_thread(store.cancel, reminder_id)
        if not ok:
            raise HTTPException(
                status_code=404,
                detail={"code": "reminder_not_found", "message": f"未知提醒 {reminder_id!r}"},
            )
        emit_product_event(
            state,
            EVENT_SCHEDULE_CHANGED,
            {
                "kind": "reminder",
                "schedule_id": reminder_id,
                "status": "cancelled",
                "message": "提醒已取消",
            },
        )
        return {"cancelled": True, "reminder_id": reminder_id}

    # ——— UA-2：心跳长期关注任务 ———

    _HB_NOT_FOUND = frozenset({"task_not_found"})
    _HB_CONFLICT = frozenset(
        {
            "task_not_active",
            "task_cancelled",
            "task_paused",
            "user_schedule_priority",
            "config_version_mismatch",
            "agent_cannot_resume_user_paused_task",
        }
    )

    def _heartbeat() -> Any:
        rt = deps.get_runtime()
        hb = getattr(rt, "heartbeat", None)
        if hb is None:
            raise feature_unavailable(
                "heartbeat",
                "当前后端没有 Heartbeat 服务（需 UA-2 候选后端提供，记录为 BACKEND_DEPENDENCY）",
            )
        return hb

    def _hb_contracts() -> Any:
        module = _lazy_module("universal_agent.agent.runtime.heartbeat.contracts")
        if module is None:
            raise feature_unavailable("heartbeat", "Heartbeat 契约模块不可用")
        return module

    def _hb_http_error(exc: Exception) -> HTTPException:
        code = str(getattr(exc, "code", None) or "heartbeat_error")
        message = str(getattr(exc, "message", None) or exc)
        if code in _HB_NOT_FOUND:
            status = 404
        elif code in _HB_CONFLICT:
            status = 409
        else:
            status = 400
        return HTTPException(status_code=status, detail={"code": code, "message": message})

    def _hb_enum(name: str, value: Any, *, field: str) -> Any:
        if value is None:
            return None
        contracts = _hb_contracts()
        enum_cls = getattr(contracts, name)
        try:
            return enum_cls(value)
        except ValueError as exc:
            allowed = ", ".join(str(getattr(item, "value", item)) for item in enum_cls)
            raise error_bad_request(
                f"invalid_{field}", f"{field} 必须是以下之一：{allowed}"
            ) from exc

    def _hb_budget(raw: dict[str, Any] | None) -> Any:
        if raw is None:
            return None
        contracts = _hb_contracts()
        try:
            return contracts.HeartbeatBudget(**(raw or {}))
        except ValidationError as exc:
            raise error_bad_request("invalid_budget", str(exc)) from exc

    def _hb_notification(raw: dict[str, Any] | None) -> Any:
        if raw is None:
            return None
        contracts = _hb_contracts()
        try:
            return contracts.HeartbeatNotificationPref(**(raw or {}))
        except ValidationError as exc:
            raise error_bad_request("invalid_notification", str(exc)) from exc

    @router.get("/heartbeat/status")
    async def heartbeat_status(request: Request) -> dict[str, Any]:
        require_loopback(request, what="查看心跳任务状态")
        return _dump(_heartbeat().status())

    @router.get("/heartbeat/tasks")
    async def heartbeat_list_tasks(
        request: Request, status: str | None = Query(default=None)
    ) -> list[dict[str, Any]]:
        require_loopback(request, what="查看心跳任务列表")
        hb = _heartbeat()
        items: list[dict[str, Any]] = []
        for task in hb.list_tasks():
            task_status = getattr(
                getattr(task, "status", None), "value", str(getattr(task, "status", ""))
            )
            if status is not None and task_status != status:
                continue
            detail = hb.describe_task(task.task_id)
            if detail is not None:
                items.append(dict(detail))
        return items

    @router.post("/heartbeat/tasks", status_code=201)
    async def heartbeat_create_task(
        payload: HeartbeatTaskCreate, request: Request
    ) -> dict[str, Any]:
        require_loopback(request, what="创建心跳任务")
        hb = _heartbeat()
        try:
            next_at = (
                _parse_iso(
                    payload.next_check_at, field="next_check_at", code="invalid_next_check_at"
                )
                if payload.next_check_at
                else None
            )
            task = await hb.create_task(
                title=payload.title,
                objective=payload.objective,
                exploration_directions=payload.exploration_directions,
                authorization_ref=payload.authorization_ref,
                scope=payload.scope,
                schedule_mode=_hb_enum(
                    "HeartbeatScheduleMode", payload.schedule_mode or "agent", field="schedule_mode"
                ),
                interval_seconds=payload.interval_seconds,
                next_check_at=next_at,
                resource_policy=_hb_enum(
                    "ResourcePolicy", payload.resource_policy, field="resource_policy"
                ),
                priority=payload.priority,
                budget=_hb_budget(payload.budget),
                notification=_hb_notification(payload.notification),
                actor="user",
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise _hb_http_error(exc) from exc
        detail = hb.describe_task(task.task_id)
        return dict(detail) if detail is not None else {"task": _dump(task)}

    @router.get("/heartbeat/tasks/{task_id}")
    async def heartbeat_get_task(task_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="查看心跳任务详情")
        detail = _heartbeat().describe_task(task_id)
        if detail is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "task_not_found", "message": f"未知心跳任务 {task_id!r}"},
            )
        return dict(detail)

    @router.patch("/heartbeat/tasks/{task_id}")
    async def heartbeat_patch_task(
        task_id: str, payload: HeartbeatTaskPatch, request: Request
    ) -> dict[str, Any]:
        require_loopback(request, what="修改心跳任务")
        hb = _heartbeat()
        kwargs: dict[str, Any] = {
            "actor": "user",
            "reason": (payload.reason or "user_update")[:200],
        }
        try:
            for name in sorted(payload.model_fields_set - {"reason"}):
                value = getattr(payload, name)
                if name == "budget":
                    kwargs["budget"] = _hb_budget(value)
                elif name == "notification":
                    kwargs["notification"] = _hb_notification(value)
                elif name == "next_check_at":
                    kwargs["next_check_at"] = (
                        _parse_iso(value, field="next_check_at", code="invalid_next_check_at")
                        if isinstance(value, str)
                        else None
                    )
                elif name == "schedule_mode":
                    if value is None:
                        raise error_bad_request("invalid_schedule_mode", "schedule_mode 不能为空")
                    kwargs[name] = _hb_enum("HeartbeatScheduleMode", value, field=name)
                elif name == "resource_policy":
                    kwargs[name] = _hb_enum("ResourcePolicy", value, field=name)
                elif name == "schedule_owner":
                    if value is None:
                        raise error_bad_request("invalid_schedule_owner", "schedule_owner 不能为空")
                    kwargs[name] = _hb_enum("ScheduleOwner", value, field=name)
                elif name in ("title", "objective", "priority", "exploration_directions"):
                    if value is None:
                        raise error_bad_request(f"invalid_{name}", f"{name} 不能为空")
                    kwargs[name] = value
                elif name == "agent_schedule_allowed":
                    if not isinstance(value, bool):
                        raise error_bad_request(
                            "invalid_agent_schedule_allowed", "agent_schedule_allowed 必须是布尔值"
                        )
                    kwargs[name] = value
                elif name in ("interval_seconds", "authorization_ref"):
                    kwargs[name] = value
            task = await hb.update_task(task_id, **kwargs)
        except HTTPException:
            raise
        except Exception as exc:
            raise _hb_http_error(exc) from exc
        detail = hb.describe_task(task.task_id)
        return dict(detail) if detail is not None else {"task": _dump(task)}

    def _hb_action_reason(payload: HeartbeatAction | None, default: str) -> str:
        return ((payload.reason if payload is not None else None) or default)[:200]

    @router.post("/heartbeat/tasks/{task_id}/pause")
    async def heartbeat_pause_task(
        task_id: str, request: Request, payload: HeartbeatAction | None = None
    ) -> dict[str, Any]:
        require_loopback(request, what="暂停心跳任务")
        hb = _heartbeat()
        try:
            task = await hb.pause_task(
                task_id, actor="user", reason=_hb_action_reason(payload, "user_paused")
            )
        except Exception as exc:
            raise _hb_http_error(exc) from exc
        detail = hb.describe_task(task.task_id)
        return dict(detail) if detail is not None else {"task": _dump(task)}

    @router.post("/heartbeat/tasks/{task_id}/resume")
    async def heartbeat_resume_task(
        task_id: str, request: Request, payload: HeartbeatAction | None = None
    ) -> dict[str, Any]:
        require_loopback(request, what="恢复心跳任务")
        hb = _heartbeat()
        try:
            task = await hb.resume_task(
                task_id, actor="user", reason=_hb_action_reason(payload, "user_resumed")
            )
        except Exception as exc:
            raise _hb_http_error(exc) from exc
        detail = hb.describe_task(task.task_id)
        return dict(detail) if detail is not None else {"task": _dump(task)}

    @router.post("/heartbeat/tasks/{task_id}/cancel")
    async def heartbeat_cancel_task(
        task_id: str, request: Request, payload: HeartbeatAction | None = None
    ) -> dict[str, Any]:
        require_loopback(request, what="取消心跳任务")
        hb = _heartbeat()
        try:
            task = await hb.cancel_task(
                task_id, actor="user", reason=_hb_action_reason(payload, "user_cancelled")
            )
        except Exception as exc:
            raise _hb_http_error(exc) from exc
        detail = hb.describe_task(task.task_id)
        return dict(detail) if detail is not None else {"task": _dump(task)}

    @router.post("/heartbeat/tasks/{task_id}/run-now")
    async def heartbeat_run_now(task_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="立即执行心跳检查")
        hb = _heartbeat()
        try:
            record = await hb.run_now(task_id, actor="user")
        except Exception as exc:
            raise _hb_http_error(exc) from exc
        return {"check": _dump(record), "task": hb.describe_task(task_id)}

    @router.post("/heartbeat/tasks/{task_id}/autonomy")
    async def heartbeat_set_autonomy(
        task_id: str, payload: HeartbeatAutonomy, request: Request
    ) -> dict[str, Any]:
        require_loopback(request, what="切换心跳任务自主调度")
        hb = _heartbeat()
        reason = (
            payload.reason
            or ("user_enable_autonomy" if payload.enabled else "user_disable_autonomy")
        )[:200]
        try:
            task = await hb.update_task(
                task_id, agent_schedule_allowed=payload.enabled, actor="user", reason=reason
            )
        except Exception as exc:
            raise _hb_http_error(exc) from exc
        detail = hb.describe_task(task.task_id)
        return dict(detail) if detail is not None else {"task": _dump(task)}

    # ——— UA-2：统一调度引擎（只读查询 + 暂停/恢复/取消） ———

    def _scheduler() -> Any:
        rt = deps.get_runtime()
        sched = getattr(rt, "scheduler", None)
        if sched is None:
            raise feature_unavailable(
                "scheduler", "当前后端没有统一调度引擎（需 UA-2 候选后端提供）"
            )
        return sched

    def _sched_enums(names: tuple[str, ...]) -> tuple[Any, ...]:
        module = _lazy_module("universal_agent.platform.infrastructure.scheduler.contracts")
        if module is None:
            raise feature_unavailable("scheduler", "调度契约模块不可用")
        return tuple(getattr(module, name) for name in names)

    @router.get("/schedules")
    async def list_schedules(
        kind: str | None = Query(default=None),
        status: str | None = Query(default=None),
        include_cancelled: bool = Query(default=True),
        limit: int = Query(default=100, ge=1, le=_MAX_PAGE),
        cursor: str | None = Query(default=None),
    ) -> dict[str, Any]:
        sched = _scheduler()
        kind_enum, status_enum = _sched_enums(("ScheduleKind", "ScheduleStatus"))
        kind_value = _enum_value(kind_enum, kind, field="kind") if kind else None
        status_value = _enum_value(status_enum, status, field="status") if status else None
        schedules = sched.list_schedules(
            kind=kind_value, status=status_value, include_cancelled=include_cancelled
        )
        items = [_dump(item) for item in schedules]
        items.sort(
            key=lambda item: (
                str(item.get("next_fire_at") or "9999-12-31T23:59:59+00:00"),
                str(item.get("id")),
            )
        )
        page, next_cursor = _page(items, limit=limit, cursor=cursor)
        return {
            "items": page,
            "total": len(items),
            "limit": limit,
            "next_cursor": next_cursor,
            "now": iso_now(),
        }

    @router.get("/schedules/{schedule_id}")
    async def get_schedule(schedule_id: str) -> dict[str, Any]:
        sched = _scheduler()
        schedule = sched.get_schedule(schedule_id)
        if schedule is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "schedule_not_found", "message": f"未知调度 {schedule_id!r}"},
            )
        return {"schedule": _dump(schedule)}

    def _schedule_action(schedule_id: str, action: str) -> dict[str, Any]:
        sched = _scheduler()
        try:
            if action == "cancel":
                cancelled = bool(sched.cancel_schedule(schedule_id))
                if not cancelled:
                    raise HTTPException(
                        status_code=404,
                        detail={
                            "code": "schedule_not_found",
                            "message": f"未知调度或已取消：{schedule_id!r}",
                        },
                    )
                emit_product_event(
                    state,
                    EVENT_SCHEDULE_CHANGED,
                    {
                        "kind": "schedule",
                        "schedule_id": schedule_id,
                        "status": "cancelled",
                        "message": "调度已取消",
                    },
                )
                return {"cancelled": True, "schedule_id": schedule_id}
            schedule = (
                sched.pause_schedule(schedule_id)
                if action == "pause"
                else sched.resume_schedule(schedule_id)
            )
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "schedule_not_found", "message": f"未知调度 {schedule_id!r}"},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "SCHEDULE_STATE_CONFLICT", "message": str(exc)},
            ) from exc
        data = _dump(schedule)
        emit_product_event(
            state,
            EVENT_SCHEDULE_CHANGED,
            {
                "kind": "schedule",
                "schedule_id": schedule_id,
                "status": str(data.get("status") or action),
                "message": "调度已暂停" if action == "pause" else "调度已恢复",
            },
        )
        return {"schedule": data}

    @router.post("/schedules/{schedule_id}/pause")
    async def pause_schedule(schedule_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="暂停调度")
        return _schedule_action(schedule_id, "pause")

    @router.post("/schedules/{schedule_id}/resume")
    async def resume_schedule(schedule_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="恢复调度")
        return _schedule_action(schedule_id, "resume")

    @router.post("/schedules/{schedule_id}/cancel")
    async def cancel_schedule(schedule_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="取消调度")
        return _schedule_action(schedule_id, "cancel")

    def _trigger_list(
        *,
        schedule_id: str | None,
        kind: str | None,
        status: str | None,
        origin: str | None,
        rule_id: str | None,
        limit: int,
        cursor: str | None,
    ) -> dict[str, Any]:
        sched = _scheduler()
        kind_enum, status_enum, origin_enum = _sched_enums(
            ("ScheduleKind", "TriggerStatus", "TriggerOrigin")
        )
        records = sched.list_triggers(
            schedule_id=schedule_id,
            kind=_enum_value(kind_enum, kind, field="kind") if kind else None,
            status=_enum_value(status_enum, status, field="status") if status else None,
            origin=_enum_value(origin_enum, origin, field="origin") if origin else None,
            rule_id=rule_id,
        )
        items = [_dump(item) for item in records]
        items.sort(
            key=lambda item: (str(item.get("scheduled_for") or ""), str(item.get("id"))),
            reverse=True,
        )
        page, next_cursor = _page(items, limit=limit, cursor=cursor)
        return {
            "items": page,
            "total": len(items),
            "limit": limit,
            "next_cursor": next_cursor,
            "now": iso_now(),
        }

    @router.get("/triggers")
    async def list_triggers(
        schedule_id: str | None = Query(default=None),
        kind: str | None = Query(default=None),
        status: str | None = Query(default=None),
        origin: str | None = Query(default=None),
        rule_id: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=_MAX_PAGE),
        cursor: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return _trigger_list(
            schedule_id=schedule_id,
            kind=kind,
            status=status,
            origin=origin,
            rule_id=rule_id,
            limit=limit,
            cursor=cursor,
        )

    @router.get("/schedules/{schedule_id}/triggers")
    async def list_schedule_triggers(
        schedule_id: str,
        limit: int = Query(default=100, ge=1, le=_MAX_PAGE),
        cursor: str | None = Query(default=None),
    ) -> dict[str, Any]:
        sched = _scheduler()
        if sched.get_schedule(schedule_id) is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "schedule_not_found", "message": f"未知调度 {schedule_id!r}"},
            )
        return _trigger_list(
            schedule_id=schedule_id,
            kind=None,
            status=None,
            origin=None,
            rule_id=None,
            limit=limit,
            cursor=cursor,
        )

    # ——— UA-2：事件触发规则（只读 + 暂停/恢复/取消） ———

    def _events_service() -> Any:
        rt = deps.get_runtime()
        events = getattr(rt, "events", None)
        if events is None:
            raise feature_unavailable("events", "当前后端没有事件触发服务（需 UA-2 候选后端提供）")
        return events

    def _event_enums() -> Any:
        module = _lazy_module("universal_agent.platform.events.contracts")
        if module is None:
            raise feature_unavailable("events", "事件触发契约模块不可用")
        return module

    @router.get("/events/rules")
    async def list_event_rules(
        status: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=_MAX_PAGE),
        cursor: str | None = Query(default=None),
    ) -> dict[str, Any]:
        service = _events_service()
        status_value = (
            _enum_value(_event_enums().RuleStatus, status, field="status") if status else None
        )
        rules = service.list_rules(status=status_value)
        items = [_dump(rule) for rule in rules]
        page, next_cursor = _page(items, limit=limit, cursor=cursor)
        return {"items": page, "total": len(items), "limit": limit, "next_cursor": next_cursor}

    @router.get("/events/rules/{rule_id}")
    async def get_event_rule(rule_id: str) -> dict[str, Any]:
        rule = _events_service().get_rule(rule_id)
        if rule is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "rule_not_found", "message": f"未知事件规则 {rule_id!r}"},
            )
        return {"rule": _dump(rule)}

    def _rule_action(rule_id: str, action: str) -> dict[str, Any]:
        service = _events_service()
        try:
            if action == "cancel":
                if not service.cancel_rule(rule_id):
                    raise HTTPException(
                        status_code=404,
                        detail={
                            "code": "rule_not_found",
                            "message": f"未知事件规则或已取消：{rule_id!r}",
                        },
                    )
                emit_product_event(
                    state,
                    EVENT_SCHEDULE_CHANGED,
                    {
                        "kind": "event_rule",
                        "schedule_id": rule_id,
                        "status": "cancelled",
                        "message": "事件触发规则已取消",
                    },
                )
                return {"cancelled": True, "rule_id": rule_id}
            rule = (
                service.pause_rule(rule_id) if action == "pause" else service.resume_rule(rule_id)
            )
        except HTTPException:
            raise
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "rule_not_found", "message": f"未知事件规则 {rule_id!r}"},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "RULE_STATE_CONFLICT", "message": str(exc)},
            ) from exc
        data = _dump(rule)
        emit_product_event(
            state,
            EVENT_SCHEDULE_CHANGED,
            {
                "kind": "event_rule",
                "schedule_id": rule_id,
                "status": str(data.get("status") or action),
                "message": "事件触发规则已暂停" if action == "pause" else "事件触发规则已恢复",
            },
        )
        return {"rule": data}

    @router.post("/events/rules/{rule_id}/pause")
    async def pause_event_rule(rule_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="暂停事件触发规则")
        return _rule_action(rule_id, "pause")

    @router.post("/events/rules/{rule_id}/resume")
    async def resume_event_rule(rule_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="恢复事件触发规则")
        return _rule_action(rule_id, "resume")

    @router.post("/events/rules/{rule_id}/cancel")
    async def cancel_event_rule(rule_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="取消事件触发规则")
        return _rule_action(rule_id, "cancel")

    @router.get("/events/triggers")
    async def list_event_triggers(
        rule_id: str | None = Query(default=None),
        status: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=_MAX_PAGE),
        cursor: str | None = Query(default=None),
    ) -> dict[str, Any]:
        service = _events_service()
        module = _event_enums()
        status_value = _enum_value(module.TriggerStatus, status, field="status") if status else None
        records = service.list_triggers(rule_id=rule_id, status=status_value)
        items = [_dump(record) for record in records]
        items.sort(
            key=lambda item: (str(item.get("scheduled_for") or ""), str(item.get("id"))),
            reverse=True,
        )
        page, next_cursor = _page(items, limit=limit, cursor=cursor)
        return {"items": page, "total": len(items), "limit": limit, "next_cursor": next_cursor}

    # ——— UA-2：主动服务决策（只读） ———

    def _proactive() -> Any:
        rt = deps.get_runtime()
        proactive = getattr(rt, "proactive", None)
        if proactive is None:
            raise feature_unavailable(
                "proactive", "当前后端没有主动服务引擎（需 UA-2 候选后端提供）"
            )
        return proactive

    def _proactive_enums() -> Any:
        module = _lazy_module("universal_agent.agent.runtime.proactive.contracts")
        if module is None:
            raise feature_unavailable("proactive", "主动服务契约模块不可用")
        return module

    @router.get("/proactive/status")
    async def proactive_status() -> dict[str, Any]:
        proactive = _proactive()
        store = proactive.store
        all_decisions = store.list_decisions()
        by_kind: dict[str, int] = {}
        by_status: dict[str, int] = {}
        for record in all_decisions:
            kind = str(getattr(getattr(record, "decision", None), "value", record.decision))
            status = str(getattr(getattr(record, "status", None), "value", record.status))
            by_kind[kind] = by_kind.get(kind, 0) + 1
            by_status[status] = by_status.get(status, 0) + 1
        snapshot: Any = None
        with contextlib.suppress(Exception):
            raw = store.state_snapshot()
            snapshot = _dump(raw) if hasattr(raw, "model_dump") else raw
        return {
            "enabled": True,
            "decisions_total": len(all_decisions),
            "by_kind": by_kind,
            "by_status": by_status,
            "state": snapshot,
            "generated_at": iso_now(),
        }

    @router.get("/proactive/decisions")
    async def list_proactive_decisions(
        decision_of: str | None = Query(default=None),
        status: str | None = Query(default=None),
        trigger_id: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=_MAX_PAGE),
        cursor: str | None = Query(default=None),
    ) -> dict[str, Any]:
        proactive = _proactive()
        module = _proactive_enums()
        if decision_of:
            allowed = {str(getattr(item, "value", item)) for item in module.DecisionKind}
            if decision_of not in allowed:
                raise error_bad_request(
                    "INVALID_QUERY",
                    f"decision_of 非法：{decision_of!r}；可选：{', '.join(sorted(allowed))}",
                )
        status_value = (
            _enum_value(module.DecisionStatus, status, field="status") if status else None
        )
        records = proactive.store.list_decisions(
            trigger_id=trigger_id, decision_of=decision_of, status=status_value
        )
        items = [_dump(record) for record in records]
        items.sort(
            key=lambda item: (str(item.get("created_at") or ""), str(item.get("decision_id"))),
            reverse=True,
        )
        page, next_cursor = _page(items, limit=limit, cursor=cursor)
        return {
            "items": page,
            "total": len(items),
            "limit": limit,
            "next_cursor": next_cursor,
            "enabled": True,
        }

    @router.get("/proactive/decisions/{decision_id}")
    async def get_proactive_decision(decision_id: str) -> dict[str, Any]:
        proactive = _proactive()
        record = proactive.store.get_decision(decision_id)
        if record is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "decision_not_found", "message": f"未知决策 {decision_id!r}"},
            )
        return {"decision": _dump(record)}

    # ——— 会话任务记忆 / 上下文运行信息（Context 2.0 事件投影，只读） ———

    async def _session_log(session_id: str) -> Any:
        rt = deps.get_runtime()
        return await deps.open_session(rt, session_id)

    def _event_rows(log: Any, types: set[str], *, limit: int = 100) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for event in log.events:
            name = str(event.type)
            if name not in types:
                continue
            row: dict[str, Any] = {
                "seq": event.seq,
                "type": name,
                "ts": event.ts.isoformat() if hasattr(event.ts, "isoformat") else str(event.ts),
                "data": event.data,
            }
            rows.append(row)
        return rows[-limit:]

    @router.get("/sessions/{session_id}/task-memory")
    async def session_task_memory(session_id: str) -> dict[str, Any]:
        rt = deps.get_runtime()
        log = await _session_log(session_id)
        records = _event_rows(log, {"task/memory"}, limit=200)
        lifecycle = _event_rows(log, {"task/lifecycle"}, limit=50)
        # 当前活动记录：同一 record_id 取最后一次写入，且最后一次写入不是 retired/superseded。
        latest: dict[str, dict[str, Any]] = {}
        for row in records:
            data = row["data"] if isinstance(row["data"], dict) else {}
            record_id = data.get("record_id")
            if isinstance(record_id, str):
                latest[record_id] = {**data, "seq": row["seq"], "ts": row["ts"]}
        active = [
            item for item in latest.values() if str(item.get("status") or "active") == "active"
        ]
        current_task_id: str | None = None
        for row in reversed(lifecycle):
            data = row["data"] if isinstance(row["data"], dict) else {}
            task_id = data.get("task_id")
            if isinstance(task_id, str):
                current_task_id = task_id
                break
        return {
            "session_id": session_id,
            "context_2_0": bool(getattr(rt.settings, "context_2_0", False)),
            "current_task_id": current_task_id,
            "active": active,
            "records": records,
            "lifecycle": lifecycle,
        }

    @router.get("/sessions/{session_id}/context")
    async def session_context(session_id: str) -> dict[str, Any]:
        rt = deps.get_runtime()
        log = await _session_log(session_id)
        settings = rt.settings
        diagnostics = []
        for row in _event_rows(log, {"context/diagnostic"}, limit=50):
            data = row["data"] if isinstance(row["data"], dict) else {}
            diagnostics.append({"seq": row["seq"], "ts": row["ts"], **_scalar_summary(data)})
        compactions = [
            {"seq": row["seq"], "ts": row["ts"], **_scalar_summary(row["data"])}
            for row in _event_rows(log, {"compaction"}, limit=20)
            if isinstance(row["data"], dict)
        ]
        trims = [
            {"seq": row["seq"], "ts": row["ts"], **_scalar_summary(row["data"])}
            for row in _event_rows(log, {"context/trimmed"}, limit=20)
            if isinstance(row["data"], dict)
        ]
        token_guard: Any = None
        if hasattr(rt, "_token_guard_view"):
            with contextlib.suppress(Exception):
                token_guard = rt._token_guard_view()
        if token_guard is None:
            token_guard = settings_with_budget(rt).get("llm_budget") or {}
        return {
            "session_id": session_id,
            "context_2_0": bool(getattr(settings, "context_2_0", False)),
            "context_dynamic": bool(getattr(settings, "context_dynamic", False)),
            "context_recall": bool(getattr(settings, "context_recall", False)),
            "budgets": {
                "task_state_core_chars": getattr(settings, "task_state_core_chars", None),
                "task_state_dynamic_chars": getattr(settings, "task_state_dynamic_chars", None),
                "lightweight_task_ttl_turns": getattr(settings, "lightweight_task_ttl_turns", None),
                "conservative_window_tokens": getattr(settings, "conservative_window_tokens", None),
            },
            "token_guard": token_guard,
            "compactions": compactions,
            "trims": trims,
            "diagnostics": diagnostics,
            "note": "只返回预算计数与诊断元数据；不返回系统提示词、消息正文或密钥",
        }

    # 合并适配：后端 main 已提供 /heartbeat/* 等路由，避免重复注册造成 OpenAPI
    # operation id 冲突与路由行为不确定。此处按前缀剔除已由后端覆盖的路由。
    if exclude_prefixes:
        router.routes = [
            r
            for r in router.routes
            if not any(getattr(r, "path", "").startswith(p) for p in exclude_prefixes)
        ]
    api.include_router(router)


__all__ = ["register_ops_routes"]
