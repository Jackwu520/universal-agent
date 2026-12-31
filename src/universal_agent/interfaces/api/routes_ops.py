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
from pydantic import BaseModel, Field

from universal_agent.interfaces.api.auth import ObjectAccess, session_visible, task_visible
from universal_agent.interfaces.api.product_support import (
    EVENT_SCHEDULE_CHANGED,
    ApiDeps,
    emit_product_event,
    error_bad_request,
    error_conflict,
    feature_unavailable,
    iso_now,
    page_slice,
    parse_offset_cursor,
    require_loopback,
)
from universal_agent.interfaces.api.product_views import settings_with_budget
from universal_agent.kernel.clock import parse_iso_utc
from universal_agent.scheduler.reminders import ReminderKind

# 通知历史 / ack 的进程内上限已在 NoticeHistory 里约束（200 条）。
_MAX_PAGE = 200


# ———————————————————————————— 通用小工具 ————————————————————————————


def _parse_iso(raw: str, *, field: str, code: str) -> datetime:
    text = (raw or "").strip()
    if not text:
        raise error_bad_request(code, f"{field} 不能为空")
    try:
        return parse_iso_utc(text, naive_timezone=UTC)
    except ValueError as exc:
        raise error_bad_request(code, f"{field} 必须是 ISO 8601 时间：{raw!r}") from exc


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


# 模块内旧名保留为共享实现的别名。
_offset = parse_offset_cursor
_page = page_slice


def _dump(model: Any) -> dict[str, Any]:
    if hasattr(model, "model_dump"):
        data: dict[str, Any] = model.model_dump(mode="json")
        return data
    return {"value": str(model)}


def _not_found(code: str, message: str) -> HTTPException:
    return HTTPException(status_code=404, detail={"code": code, "message": message})


def _optional_enum(enum_cls: Any, raw: str | None, *, field: str) -> Any:
    return _enum_value(enum_cls, raw, field=field) if raw else None


def _sort_desc(items: list[dict[str, Any]], *fields: str) -> None:
    items.sort(key=lambda item: tuple(str(item.get(field) or "") for field in fields), reverse=True)


def _paged_response(
    items: list[dict[str, Any]],
    *,
    limit: int,
    cursor: str | None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    page, next_cursor = _page(items, limit=limit, cursor=cursor)
    payload: dict[str, Any] = {
        "items": page,
        "total": len(items),
        "limit": limit,
        "next_cursor": next_cursor,
    }
    if extra:
        payload.update(extra)
    return payload


def _contract_module(feature: str, module_name: str, message: str) -> Any:
    module = _lazy_module(module_name)
    if module is None:
        raise feature_unavailable(feature, message)
    return module


def _emit_schedule_event(
    state: Any, *, kind: str, schedule_id: str, status: str, message: str
) -> None:
    emit_product_event(
        state,
        EVENT_SCHEDULE_CHANGED,
        {"kind": kind, "schedule_id": schedule_id, "status": status, "message": message},
    )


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


# ———————————————————————————— 注册入口 ————————————————————————————


def register_ops_routes(api: Any, deps: ApiDeps) -> None:
    state = deps.state
    router = APIRouter()
    objects = ObjectAccess(deps.get_runtime)

    def _require_feature(attr: str, feature: str, message: str) -> Any:
        value = getattr(deps.get_runtime(), attr, None)
        if value is None:
            raise feature_unavailable(feature, message)
        return value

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

    def _notice_window(request: Request) -> tuple[list[dict[str, Any]], str, int]:
        items = [
            item
            for item in state.notice_history.items(limit=_MAX_PAGE)
            if objects.notice_event_visible(request, item["type"], item["data"])
        ]
        # 本机控制台能管理旧记录，不能代设备用户推进游标。
        key = (
            "control_notice_ack_id"
            if getattr(request.state, "ua_control", False)
            else "notice_ack_id"
        )
        return items, key, int(getattr(state, key, 0) or 0)

    @router.get("/notices/history")
    async def notices_history(
        request: Request,
        since: int | None = Query(default=None, ge=0),
        limit: int = Query(default=50, ge=1, le=_MAX_PAGE),
    ) -> dict[str, Any]:
        recent, _, ack_id = _notice_window(request)
        items = [item for item in recent if since is None or item["id"] > since][-limit:]
        return {
            "items": items,
            "last_id": recent[-1]["id"] if recent else 0,
            "ack_id": ack_id,
            "unread": sum(1 for item in recent if int(item["id"]) > ack_id),
            "persistent": False,
            "note": "通知历史为服务进程内有界缓冲（重启即清空）；可靠持久化通知由后端 TASK-09 提供",
        }

    @router.post("/notices/ack")
    async def notices_ack(payload: NoticeAckRequest, request: Request) -> dict[str, Any]:
        recent, key, previous = _notice_window(request)
        last_id = recent[-1]["id"] if recent else 0
        target = max(
            (
                item["id"]
                for item in recent
                if payload.last_id is None or item["id"] <= payload.last_id
            ),
            default=0,
        )
        current = max(previous, target)
        setattr(state, key, current)
        unread = sum(1 for item in recent if int(item["id"]) > current)
        return {"acked": current, "last_id": last_id, "unread": unread}

    # ——— R04：通知态四态诊断（只补通知，不重跑业务） ———

    @router.get("/notify-state/recovery-candidates")
    async def notify_state_recovery_candidates(request: Request) -> dict[str, Any]:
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
            and task_visible(request, task)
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
            raise _not_found("job_not_found", f"没有找到作业 {job_id!r}")
        return {"cancelled": True, "job_id": job_id}

    # ——— 提醒（复用 ReminderStore / ReminderScheduler） ———

    def _reminder_store() -> Any:
        scheduler = _require_feature("reminders", "reminders", "当前装配没有提醒服务")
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
        _emit_schedule_event(
            state,
            kind="reminder",
            schedule_id=reminder.id,
            status="created",
            message=f"已创建提醒：{reminder.text[:40]}",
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
            raise _not_found("reminder_not_found", f"未知提醒 {reminder_id!r}") from exc
        except ValueError as exc:
            raise error_bad_request("REMINDER_INVALID", str(exc)) from exc
        _emit_schedule_event(
            state,
            kind="reminder",
            schedule_id=reminder.id,
            status="updated",
            message=f"已更新提醒：{reminder.text[:40]}",
        )
        return {"reminder": reminder.to_json()}

    @router.delete("/reminders/{reminder_id}")
    async def delete_reminder(reminder_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="取消提醒")
        store = _reminder_store()
        ok = await asyncio.to_thread(store.cancel, reminder_id)
        if not ok:
            raise _not_found("reminder_not_found", f"未知提醒 {reminder_id!r}")
        _emit_schedule_event(
            state,
            kind="reminder",
            schedule_id=reminder_id,
            status="cancelled",
            message="提醒已取消",
        )
        return {"cancelled": True, "reminder_id": reminder_id}

    # ——— UA-2：统一调度引擎（只读查询 + 暂停/恢复/取消） ———

    def _scheduler() -> Any:
        return _require_feature(
            "scheduler", "scheduler", "当前后端没有统一调度引擎（需 UA-2 候选后端提供）"
        )

    def _sched_enums(names: tuple[str, ...]) -> tuple[Any, ...]:
        module = _contract_module(
            "scheduler", "universal_agent.scheduler.contracts", "调度契约模块不可用"
        )
        return tuple(getattr(module, name) for name in names)

    def _prompt_visible(request: Request, record: Any) -> bool:
        # 提示计划必须同时证明创建者与指定目标；历史按当时快照再查，不从新版本继承。
        if getattr(request.state, "ua_control", False):
            return True
        if (
            getattr(record, "kind", None) != "schedule"
            and getattr(record, "schedule_kind", None) != "schedule"
        ):
            return True  # 提醒、事件、心跳和主动任务保留各自的原协议。
        refs = (record.payload.get("created_by"), record.payload.get("session_id"))
        actual = getattr(record, "delivery_session_id", None)
        if actual and not session_visible(request, actual):
            return False
        return all(
            isinstance(sid, str) and bool(sid) and session_visible(request, sid) for sid in refs
        )

    def _visible_schedule(request: Request, sched: Any, schedule_id: str) -> Any:
        schedule = sched.get_schedule(schedule_id)
        if schedule is None or not _prompt_visible(request, schedule):
            raise _not_found("schedule_not_found", "调度不存在或未授权")
        return schedule

    def _trigger_view(sched: Any, trigger: Any) -> dict[str, Any]:
        data = _dump(trigger)
        if data.get("schedule_kind") != "schedule":
            return data
        data.pop("payload", None)
        data.pop("correlation_id", None)
        if data.get("status") == "pending":
            if not data.get("delivery_guarded"):
                delivery = "legacy_unknown"
            elif not data.get("claimed_at"):
                delivery = "waiting"
            else:
                delivery = "in_flight" if sched.prompt_running(trigger) else "unconfirmed"
                target = data.get("delivery_session_id")
                if (
                    delivery == "in_flight"
                    and target
                    and sched.prompt_current(trigger)
                    and any(
                        item.schedule_trigger_id == trigger.id
                        for item in deps.get_runtime().approvals.pending(target)
                    )
                ):
                    delivery = "waiting_approval"
        else:
            delivery = "settled"
        data["delivery"] = delivery
        # 仅固定回执码出界，不向页面返回历史异常正文、路径或原始提示词。
        if data.get("detail") not in (
            "prompt_queued",
            "missing_prompt",
            "unbound_session",
            "invalid_source",
            "busy",
            "not_found",
            "unavailable",
            "readonly",
            "workspace_mismatch",
            "no_scheduled_host",
            "unbound_workspace",
            "turn_tools_failed",
            "delivery_unconfirmed",
            "max_runs_reached",
            "turn_completed",
            "turn_interrupted",
            "turn_blocked",
            "turn_error",
            "turn_max_tokens",
            "turn_no_turn",
            "turn_forked",
            "stale_trigger",
            "schedule_paused",
            "schedule_cancelled",
            "schedule_modified",
            "superseded_by_retention",
        ):
            data["detail"] = None
        return data

    def _schedule_view(request: Request, sched: Any, schedule: Any) -> dict[str, Any]:
        data = _dump(schedule)
        if data.get("kind") == "schedule":
            payload = data.get("payload") or {}
            data["execution_bound"] = schedule.execution_bound
            data["payload"] = {
                k: payload[k] for k in ("name", "new_session", "max_runs") if k in payload
            }
            data.pop("correlation_id", None)
        # 使用与游标一起落盘的精确主键，按索引读取；不扫全局最近 N 条、不推断旧版成功。
        key = data.pop("last_trigger_id", None)
        latest = sched.get_trigger(key) if key else None
        if (
            latest is not None
            and latest.schedule_id == schedule.id
            and latest.schedule_kind == schedule.kind
            and _prompt_visible(request, latest)
        ):
            row = _trigger_view(sched, latest)
            data["last_trigger"] = {
                k: row.get(k)
                for k in (
                    "id",
                    "delivery_session_id",
                    "schedule_version",
                    "scheduled_for",
                    "fired_at",
                    "processed_at",
                    "status",
                    "delivery",
                    "claimed_at",
                    "missed_count",
                    "missed_count_lower_bound",
                )
            }
            if data.get("kind") == "schedule":
                data["last_trigger"]["detail"] = row.get("detail")
        else:
            data["last_trigger"] = None
            data["history_unavailable"] = bool(key or schedule.fire_count)
        return data

    @router.get("/schedules")
    async def list_schedules(
        request: Request,
        kind: str | None = Query(default=None),
        status: str | None = Query(default=None),
        include_cancelled: bool = Query(default=True),
        limit: int = Query(default=100, ge=1, le=_MAX_PAGE),
        cursor: str | None = Query(default=None),
    ) -> dict[str, Any]:
        sched = _scheduler()
        kind_enum, status_enum = _sched_enums(("ScheduleKind", "ScheduleStatus"))
        kind_value = _optional_enum(kind_enum, kind, field="kind")
        status_value = _optional_enum(status_enum, status, field="status")
        schedules = sched.list_schedules(
            kind=kind_value, status=status_value, include_cancelled=include_cancelled
        )
        items = [
            _schedule_view(request, sched, item)
            for item in schedules
            if _prompt_visible(request, item)
        ]
        items.sort(
            key=lambda item: (
                str(item.get("next_fire_at") or "9999-12-31T23:59:59+00:00"),
                str(item.get("id")),
            )
        )
        return _paged_response(items, limit=limit, cursor=cursor, extra={"now": iso_now()})

    @router.get("/schedules/{schedule_id}")
    async def get_schedule(schedule_id: str, request: Request) -> dict[str, Any]:
        sched = _scheduler()
        schedule = _visible_schedule(request, sched, schedule_id)
        return {"schedule": _schedule_view(request, sched, schedule)}

    def _schedule_action(request: Request, schedule_id: str, action: str) -> dict[str, Any]:
        sched = _scheduler()
        current = _visible_schedule(request, sched, schedule_id)
        if action == "resume" and current.kind == "schedule" and not current.execution_bound:
            raise HTTPException(409, detail="旧计划没有可信执行目录，请在原会话重新创建")
        try:
            if action == "cancel":
                cancelled = bool(
                    sched.cancel_schedule(schedule_id, expected_version=current.version)
                )
                if not cancelled:
                    raise _not_found("schedule_not_found", f"未知调度或已取消：{schedule_id!r}")
                _emit_schedule_event(
                    state,
                    kind="schedule",
                    schedule_id=schedule_id,
                    status="cancelled",
                    message="调度已取消",
                )
                return {"cancelled": True, "schedule_id": schedule_id}
            schedule = (
                sched.pause_schedule(schedule_id, expected_version=current.version)
                if action == "pause"
                else sched.resume_schedule(schedule_id, expected_version=current.version)
            )
        except KeyError as exc:
            raise _not_found("schedule_not_found", f"未知调度 {schedule_id!r}") from exc
        except ValueError as exc:
            raise error_conflict("SCHEDULE_STATE_CONFLICT", str(exc)) from exc
        data = _schedule_view(request, sched, schedule)
        _emit_schedule_event(
            state,
            kind="schedule",
            schedule_id=schedule_id,
            status=str(data.get("status") or action),
            message="调度已暂停" if action == "pause" else "调度已恢复",
        )
        return {"schedule": data}

    @router.post("/schedules/{schedule_id}/pause")
    async def pause_schedule(schedule_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="暂停调度")
        return _schedule_action(request, schedule_id, "pause")

    @router.post("/schedules/{schedule_id}/resume")
    async def resume_schedule(schedule_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="恢复调度")
        return _schedule_action(request, schedule_id, "resume")

    @router.post("/schedules/{schedule_id}/cancel")
    async def cancel_schedule(schedule_id: str, request: Request) -> dict[str, Any]:
        require_loopback(request, what="取消调度")
        return _schedule_action(request, schedule_id, "cancel")

    def _trigger_list(
        request: Request,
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
            kind=_optional_enum(kind_enum, kind, field="kind"),
            status=_optional_enum(status_enum, status, field="status"),
            origin=_optional_enum(origin_enum, origin, field="origin"),
            rule_id=rule_id,
        )
        visible = {
            row.id
            for row in sched.list_schedules()
            if row.kind == "schedule" and _prompt_visible(request, row)
        }
        items = [
            _trigger_view(sched, item)
            for item in records
            if _prompt_visible(request, item)
            and (item.schedule_kind != "schedule" or item.schedule_id in visible)
        ]
        _sort_desc(items, "scheduled_for", "id")
        return _paged_response(items, limit=limit, cursor=cursor, extra={"now": iso_now()})

    @router.get("/triggers")
    async def list_triggers(
        request: Request,
        schedule_id: str | None = Query(default=None),
        kind: str | None = Query(default=None),
        status: str | None = Query(default=None),
        origin: str | None = Query(default=None),
        rule_id: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=_MAX_PAGE),
        cursor: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return _trigger_list(
            request,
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
        request: Request,
        limit: int = Query(default=100, ge=1, le=_MAX_PAGE),
        cursor: str | None = Query(default=None),
    ) -> dict[str, Any]:
        sched = _scheduler()
        _visible_schedule(request, sched, schedule_id)
        return _trigger_list(
            request,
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
        return _require_feature(
            "events", "events", "当前后端没有事件触发服务（需 UA-2 候选后端提供）"
        )

    def _event_enums() -> Any:
        return _contract_module(
            "events", "universal_agent.event.contracts", "事件触发契约模块不可用"
        )

    @router.get("/events/rules")
    async def list_event_rules(
        status: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=_MAX_PAGE),
        cursor: str | None = Query(default=None),
    ) -> dict[str, Any]:
        service = _events_service()
        status_value = _optional_enum(_event_enums().RuleStatus, status, field="status")
        rules = service.list_rules(status=status_value)
        items = [_dump(rule) for rule in rules]
        return _paged_response(items, limit=limit, cursor=cursor)

    @router.get("/events/rules/{rule_id}")
    async def get_event_rule(rule_id: str) -> dict[str, Any]:
        rule = _events_service().get_rule(rule_id)
        if rule is None:
            raise _not_found("rule_not_found", f"未知事件规则 {rule_id!r}")
        return {"rule": _dump(rule)}

    def _rule_action(rule_id: str, action: str) -> dict[str, Any]:
        service = _events_service()
        try:
            if action == "cancel":
                if not service.cancel_rule(rule_id):
                    raise _not_found("rule_not_found", f"未知事件规则或已取消：{rule_id!r}")
                _emit_schedule_event(
                    state,
                    kind="event_rule",
                    schedule_id=rule_id,
                    status="cancelled",
                    message="事件触发规则已取消",
                )
                return {"cancelled": True, "rule_id": rule_id}
            rule = (
                service.pause_rule(rule_id) if action == "pause" else service.resume_rule(rule_id)
            )
        except HTTPException:
            raise
        except KeyError as exc:
            raise _not_found("rule_not_found", f"未知事件规则 {rule_id!r}") from exc
        except ValueError as exc:
            raise error_conflict("RULE_STATE_CONFLICT", str(exc)) from exc
        data = _dump(rule)
        _emit_schedule_event(
            state,
            kind="event_rule",
            schedule_id=rule_id,
            status=str(data.get("status") or action),
            message="事件触发规则已暂停" if action == "pause" else "事件触发规则已恢复",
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
        status_value = _optional_enum(module.TriggerStatus, status, field="status")
        records = service.list_triggers(rule_id=rule_id, status=status_value)
        items = [_dump(record) for record in records]
        _sort_desc(items, "scheduled_for", "id")
        return _paged_response(items, limit=limit, cursor=cursor)

    # ——— UA-2：主动服务决策（只读） ———

    def _proactive() -> Any:
        return _require_feature(
            "proactive", "proactive", "当前后端没有主动服务引擎（需 UA-2 候选后端提供）"
        )

    def _proactive_enums() -> Any:
        return _contract_module(
            "proactive", "universal_agent.proactive.contracts", "主动服务契约模块不可用"
        )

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
        status_value = _optional_enum(module.DecisionStatus, status, field="status")
        records = proactive.store.list_decisions(
            trigger_id=trigger_id, decision_of=decision_of, status=status_value
        )
        items = [_dump(record) for record in records]
        _sort_desc(items, "created_at", "decision_id")
        return _paged_response(items, limit=limit, cursor=cursor, extra={"enabled": True})

    @router.get("/proactive/decisions/{decision_id}")
    async def get_proactive_decision(decision_id: str) -> dict[str, Any]:
        proactive = _proactive()
        record = proactive.store.get_decision(decision_id)
        if record is None:
            raise _not_found("decision_not_found", f"未知决策 {decision_id!r}")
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

    api.include_router(router)


__all__ = ["register_ops_routes"]
