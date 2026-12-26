"""WebSocket 管理凭据校验：终端与语音入口共用的同一鉴权口径。

凭据三个来源（query `token=`、header `x-ua-control-token`、admin cookie）与
常量时间比较均保持不变；是否再加回环限制由各路由自行决定。
"""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import WebSocket


def presented_ws_token(websocket: WebSocket) -> str:
    """WS 凭据三个来源：query `token=`、header `x-ua-control-token`、admin cookie。"""
    for candidate in (
        websocket.query_params.get("token"),
        websocket.headers.get("x-ua-control-token"),
        websocket.cookies.get("ua_admin"),
    ):
        if candidate:
            return str(candidate)
    return ""


def ws_authorized(websocket: WebSocket, state: Any) -> bool:
    """与 `_require_admin` 同一管理凭据的常量时间比较；空凭据一律拒绝。"""
    expected = str(getattr(state, "admin_token", "") or "")
    presented = presented_ws_token(websocket)
    if not expected or not presented:
        return False
    return hmac.compare_digest(presented, expected)
