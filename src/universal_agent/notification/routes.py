"""通知业务 API（外部适配层，可依赖 FastAPI）。

所有通知路由归属本功能域；`interfaces/api/app.py` 只负责接线。
固定路径必须在动态 `/{note_id}` 之前注册，避免 `/notifications/config`
被动态段提前匹配。URL、请求参数、响应结构、权限与 SSE 协议保持兼容。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, cast

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from universal_agent.interfaces.api.auth import ObjectAccess
from universal_agent.interfaces.api.common import sse_frame
from universal_agent.interfaces.api.product_support import ApiDeps
from universal_agent.notification.adapters import EVENT_NOTIFICATION
from universal_agent.notification.contracts import NoticeAction, NoticePriority
from universal_agent.notification.service import NotificationService
from universal_agent.notification.store import NotificationPreferences


class NoticeFeedbackRequest(BaseModel):
    action: str = Field(min_length=1, max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)


class NoticePreferencesRequest(BaseModel):
    master_enabled: bool | None = None
    channels_enabled: dict[str, bool] | None = None
    types_enabled: dict[str, bool] | None = None
    dnd_start: str | None = None
    dnd_end: str | None = None
    timezone: str | None = None
    similar_cooldown_s: float | None = None
    proactive_daily_limit: int | None = None
    tasks_enabled: dict[str, bool] | None = None
    dnd_bypass_types: list[str] | None = None
    digest_enabled: bool | None = None
    digest_time: str | None = None
    digest_period_days: int | None = None
    digest_scope: list[str] | None = None


def register_notification_routes(api: Any, deps: ApiDeps, admin_dependencies: list[Any]) -> None:
    """把通知业务路由挂到 FastAPI 应用；依赖通过 ApiDeps 注入，避免循环 import。"""
    router = APIRouter()
    get_runtime = deps.get_runtime
    objects = ObjectAccess(get_runtime)

    def _notifier() -> NotificationService:
        notifier = getattr(get_runtime(), "notifications", None)
        if notifier is None:
            raise HTTPException(status_code=503, detail="notification service unavailable")
        return cast(NotificationService, notifier)

    def _visible_note(request: Request, note_id: str) -> Any:
        note = _notifier().get_notification(note_id)
        if note is None or not objects.notification_visible(request, note):
            raise HTTPException(status_code=404, detail="notification not found")
        return note

    # —— 固定路径先注册（顺序是契约的一部分） ——

    @router.get("/notifications")
    async def list_notifications(
        request: Request,
        source: str | None = None,
        type: str | None = None,
        priority_min: int | None = None,
    ) -> list[dict[str, Any]]:
        """查询通知历史（多端可同步查询同一份持久化状态）。"""
        pmin = NoticePriority(priority_min) if priority_min is not None else None
        notes = _notifier().list_notifications(source=source, type_=type, priority_min=pmin)
        return [
            n.model_dump(mode="json") for n in notes if objects.notification_visible(request, n)
        ]

    @router.get("/notifications/stream")
    async def notification_stream(request: Request) -> StreamingResponse:
        """统一通知实时流：复用 notice_bus + SSE，与既有 /notices 并行不互相计数。"""
        rt = get_runtime()

        async def generator() -> AsyncIterator[bytes]:
            queue: asyncio.Queue[Any] = asyncio.Queue()

            async def forward(payload_: Any) -> None:
                await queue.put(payload_)

            unsubscribe = rt.notice_bus.on(EVENT_NOTIFICATION, forward)
            try:
                while True:
                    try:
                        payload = await asyncio.wait_for(queue.get(), timeout=5.0)
                    except TimeoutError:
                        if await request.is_disconnected():
                            break
                        yield b": keepalive\n\n"
                        continue
                    if not getattr(request.state, "ua_control", False):
                        note_id = getattr(payload, "note_id", None)
                        note = _notifier().get_notification(note_id) if note_id else None
                        if note is None or not objects.notification_visible(request, note):
                            continue
                    data = (
                        payload.model_dump(mode="json")
                        if isinstance(payload, BaseModel)
                        else payload
                    )
                    yield sse_frame(EVENT_NOTIFICATION, data).encode("utf-8")
            finally:
                unsubscribe()

        return StreamingResponse(generator(), media_type="text/event-stream")

    @router.get("/notifications/config", dependencies=admin_dependencies)
    async def notification_config() -> dict[str, Any]:
        notifier = _notifier()
        return {
            "preferences": notifier.preferences().model_dump(mode="json"),
            "channels": [c.model_dump(mode="json") for c in notifier.list_channels()],
        }

    @router.patch("/notifications/config", dependencies=admin_dependencies)
    async def update_notification_config(payload: NoticePreferencesRequest) -> dict[str, Any]:
        notifier = _notifier()
        current = notifier.preferences().model_dump()
        updates = payload.model_dump(exclude_none=True)
        merged = {**current, **updates}
        prefs = NotificationPreferences.model_validate(merged)
        notifier.set_preferences(prefs)
        return {"ok": True, "preferences": prefs.model_dump(mode="json")}

    @router.post("/notifications/tick", dependencies=admin_dependencies)
    async def notification_tick() -> dict[str, int]:
        """手动触发一次通知维护（正常由既有 UnifiedScheduler 周期调用）。"""
        return await _notifier().tick()

    @router.post("/notifications/channels/{name}/toggle", dependencies=admin_dependencies)
    async def toggle_notification_channel(name: str, enabled: bool = True) -> dict[str, bool]:
        ok = _notifier().enable_channel(name, enabled)
        if not ok:
            raise HTTPException(status_code=404, detail="channel not registered")
        return {"ok": True}

    # —— 动态路径最后注册 ——

    @router.post("/notifications/{note_id}/feedback")
    async def notification_feedback(
        note_id: str, payload: NoticeFeedbackRequest, request: Request
    ) -> dict[str, bool]:
        """用户反馈/交互动作：只记录意图，业务变更回原系统执行，不绕过权限。"""
        try:
            action = NoticeAction(payload.action)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid notice action") from exc
        _visible_note(request, note_id)
        try:
            ok = _notifier().feedback(note_id, action, payload.payload)
        except OSError as exc:
            raise HTTPException(status_code=503, detail="通知状态保存失败，请刷新后核对") from exc
        if not ok:
            raise HTTPException(status_code=404, detail="notification not found or no-op")
        return {"ok": True}

    @router.post("/notifications/{note_id}/resend", dependencies=admin_dependencies)
    async def notification_resend(note_id: str, request: Request) -> dict[str, bool]:
        """手动重发失败通知（管理操作）。"""
        # 控制面保留原有 409 契约，设备端不可见与不存在统一返回 404。
        if not getattr(request.state, "ua_control", False):
            _visible_note(request, note_id)
        ok = await _notifier().retry_failed(note_id)
        if not ok:
            raise HTTPException(status_code=409, detail="notification not resendable")
        return {"ok": True}

    @router.get("/notifications/{note_id}")
    async def get_notification(note_id: str, request: Request) -> dict[str, Any]:
        note = _visible_note(request, note_id)
        return cast(dict[str, Any], note.model_dump(mode="json"))

    api.include_router(router)


__all__ = [
    "NoticeFeedbackRequest",
    "NoticePreferencesRequest",
    "register_notification_routes",
]
