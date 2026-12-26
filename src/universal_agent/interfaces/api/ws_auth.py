"""WebSocket 管理凭据校验：终端与语音入口共用的同一鉴权口径。

凭据三个来源（query `token=`、header `x-ua-control-token`、admin cookie）与
常量时间比较均保持不变；是否再加回环限制由各路由自行决定。
"""

from __future__ import annotations

import contextlib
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
    """与 `_require_admin` 同一管理凭据的常量时间比较；空凭据一律拒绝。"""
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
    "presented_ws_token",
    "send_ws_error",
    "ws_authorized",
]
