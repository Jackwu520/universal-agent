"""桌宠可视化接口：把进程内的真实操作轨迹以 SSE 推给桌面桌宠进程。

桌宠是独立进程：发指令、审批、问答、取消全部复用既有会话端点（`/sessions/...`），
这里只补一条它拿不到的只读数据——`world` 层工具执行时发出的轨迹事件
（`kernel.trajectory`：真实屏幕坐标、元素视口矩形、输入预览）。

鉴权与其它管理端点一致：回环 + 管理凭据（`admin_dependencies` 由装配传入）。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from universal_agent.interfaces.api.common import sse_frame
from universal_agent.interfaces.api.product_support import ApiDeps
from universal_agent.kernel.trajectory import TrajectoryBus, default_bus

_POLL_S = 0.12
_HEARTBEAT_S = 10.0


async def trajectory_stream(
    request: Request,
    *,
    session_id: str = "",
    since: int = 0,
    bus: TrajectoryBus = default_bus,
    poll_s: float = _POLL_S,
    heartbeat_s: float = _HEARTBEAT_S,
) -> AsyncIterator[bytes]:
    """轮询轨迹总线并输出 SSE 帧。

    不注册回调：发布发生在工具执行的线程/事件循环里，让 SSE 消费方去追 `since`
    比在发布线程里执行未知的监听代码安全得多。`session_id` 为空表示不过滤。
    """
    cursor = max(0, int(since))
    waited = 0.0
    while True:
        if await request.is_disconnected():
            return
        events = bus.recent(cursor, session_id=session_id or None)
        if events:
            for event in events:
                cursor = max(cursor, int(event["seq"]))
                yield sse_frame("pet/trajectory", event).encode("utf-8")
            waited = 0.0
            continue
        await asyncio.sleep(poll_s)
        waited += poll_s
        if waited >= heartbeat_s:
            waited = 0.0
            yield b": ping\n\n"


def register_pet_routes(api: Any, deps: ApiDeps, admin_dependencies: list[Any]) -> None:
    """挂载 `/pet/trajectory`。`deps` 与其它路由模块同形参，本模块只读总线不需要它。"""
    del deps
    router = APIRouter()

    @router.get("/pet/trajectory", dependencies=admin_dependencies)
    async def pet_trajectory(
        request: Request,
        session_id: str = Query(default=""),
        since: int = Query(default=0, ge=0),
    ) -> StreamingResponse:
        async def frames() -> AsyncIterator[bytes]:
            async for chunk in trajectory_stream(request, session_id=session_id, since=since):
                yield chunk

        return StreamingResponse(
            frames(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    api.include_router(router)
