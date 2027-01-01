"""WebSocket 管理凭据校验：终端与语音入口共用的同一鉴权口径。

主应用由统一守卫验证设备或本地控制头，并拒绝 URL 令牌。
独立挂载的历史路由不持有主应用身份，只能校验其自身管理凭据。
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable
from typing import Any

from fastapi import WebSocket

from universal_agent.interfaces.api.common import (
    ADMIN_COOKIE_NAME,
    ADMIN_TOKEN_HEADER,
    admin_token_matches,
    is_loopback_host,
)

# 未授权时在 accept 前以该码关闭；真实 uvicorn 下表现为握手 HTTP 403。
WS_BAD_AUTH_CODE = 4403


def presented_ws_token(websocket: WebSocket) -> str:
    """WS 凭据三个来源：query `token=`、header `x-ua-control-token`、admin cookie。"""
    for candidate in (
        websocket.query_params.get("token"),
        websocket.headers.get(ADMIN_TOKEN_HEADER),
        websocket.cookies.get(ADMIN_COOKIE_NAME),
    ):
        if candidate:
            return str(candidate)
    return ""


def ws_authorized(websocket: WebSocket, state: Any) -> bool:
    """已装配统一入口时，不回退旧的共享 Cookie 或 query。"""
    live = getattr(websocket.state, "ua_live", None)
    if live is not None:
        return bool(live())
    expected = str(getattr(state, "admin_token", "") or "")
    presented = presented_ws_token(websocket)
    return admin_token_matches(presented, expected)


async def authorize_websocket(websocket: WebSocket, state: Any) -> bool:
    """WS 管理凭据 + 本机回环校验；未通过时在 accept 前以 4403 关闭。"""
    if state is None or not ws_authorized(websocket, state):
        await websocket.close(code=WS_BAD_AUTH_CODE)
        return False
    client = websocket.client
    host = (client.host if client is not None else "") or ""
    if not is_loopback_host(host):
        await websocket.close(code=WS_BAD_AUTH_CODE)
        return False
    return True


async def open_ws_resource(websocket: WebSocket, factory: Callable[[], Any]) -> Any:
    """撤销或断线可能发生在 PTY/引擎启动线程返回之前，不能遗失迟到的句柄。"""
    live = getattr(websocket.state, "ua_live", None)
    if live is not None and not live():
        await websocket.close(code=WS_BAD_AUTH_CODE)
        raise asyncio.CancelledError

    def cleanup(task: asyncio.Task[Any]) -> None:
        if task.cancelled() or task.exception() is not None:
            return

        def close() -> None:
            with contextlib.suppress(Exception):
                task.result().close()

        threading.Thread(target=close, daemon=True, name="ua-ws-late-close").start()

    opening = asyncio.create_task(asyncio.to_thread(factory))
    try:
        return await asyncio.shield(opening)
    except asyncio.CancelledError:
        opening.add_done_callback(cleanup)
        raise


async def send_ws_error(
    websocket: WebSocket, code: str, message: str, *, suppress_exceptions: bool = False
) -> None:
    """发送统一 `{"type":"error","code","message"}` 帧；可选吞掉发送异常。"""
    if suppress_exceptions:
        with contextlib.suppress(Exception):
            await websocket.send_json({"type": "error", "code": code, "message": message})
    else:
        await websocket.send_json({"type": "error", "code": code, "message": message})


__all__ = [
    "WS_BAD_AUTH_CODE",
    "authorize_websocket",
    "open_ws_resource",
    "presented_ws_token",
    "send_ws_error",
    "ws_authorized",
]
