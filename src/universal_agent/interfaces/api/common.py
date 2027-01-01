"""API 层共享的回环守卫与会话工作区定位。

从 `support.py` / `product_support.py` / `product_views.py` 抽出重复实现，
403 文案、错误码与取值顺序保持逐字不变，只提供单一事实源。
"""

from __future__ import annotations

import hmac
import ipaddress
import json
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request

_LOOPBACK_HOSTS = frozenset({"localhost"})
ADMIN_TOKEN_HEADER = "x-ua-control-token"
ADMIN_COOKIE_NAME = "ua_admin"
_ADMIN_TOKEN_INVALID_MESSAGE = "管理操作需要本机回环请求与有效管理凭据"


def presented_admin_token(request: Request, *, allow_cookie: bool = True) -> str:
    """管理凭据提取：header 优先；浏览器请求可回退 HttpOnly cookie，空串表示未提供。"""
    presented = request.headers.get(ADMIN_TOKEN_HEADER, "")
    if allow_cookie and not presented:
        presented = request.cookies.get(ADMIN_COOKIE_NAME, "")
    return presented or ""


def admin_token_matches(presented: str, expected: str) -> bool:
    """管理凭据比较：空凭据或未装配期望值一律拒绝，非空走常量时间比较。"""
    if not presented or not expected:
        return False
    return hmac.compare_digest(presented.encode(), expected.encode())


def admin_token_error(message: str = _ADMIN_TOKEN_INVALID_MESSAGE) -> HTTPException:
    """管理凭据失败的统一 403 响应构造。"""
    return HTTPException(
        status_code=403,
        detail={"code": "ADMIN_TOKEN_INVALID", "message": message},
    )


def require_admin_token(
    request: Request,
    expected: str,
    *,
    allow_cookie: bool = True,
    message: str = _ADMIN_TOKEN_INVALID_MESSAGE,
) -> None:
    """提取并校验管理凭据；失败抛与历史一致的 403 ADMIN_TOKEN_INVALID。"""
    # 浏览器 Cookie 永远不是控制令牌。入口守卫已解析设备，依赖执行时再核对存活性。
    if allow_cookie and getattr(request.state, "ua_device_id", None):
        if request.state.ua_live():
            return
        raise admin_token_error(message)
    presented = presented_admin_token(request, allow_cookie=False)
    if not admin_token_matches(presented, expected):
        raise admin_token_error(message)


def sse_frame(event_type: str, data: Any, *, event_id: int | None = None) -> str:
    """SSE 数据帧：统一 `{"type", "data"}` JSON 包装与 `data:` 行格式。"""
    payload = json.dumps({"type": event_type, "data": data}, ensure_ascii=False, default=str)
    prefix = f"id: {event_id}\n" if event_id is not None else ""
    return f"{prefix}data: {payload}\n\n"


def is_loopback_host(host: str) -> bool:
    if host in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def require_loopback(request: Request, *, what: str = "该操作") -> None:
    """写操作只接受本机回环请求（与既有 /goal 可信入口同一口径，不等于身份鉴权）。"""
    client = request.client
    host = client.host if client is not None else ""
    if not is_loopback_host(host):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "LOCAL_LOOPBACK_ONLY",
                "message": f"{what}只接受来自本机回环地址的请求；本部署没有身份鉴权，不能直接开放到外部网络",
            },
        )


def session_workspace(log: Any, runtime: Any) -> Path | None:
    """会话的工作区根：绑定目录优先，个人会话固定到个人目录，其余兼容默认工作区。

    个人会话绝不回退到全局执行根，否则取消挂载后其他会话切到 B，个人会话的
    核验/产物/评估会指向 B，出现「界面是个人会话、实际写进别的项目」。
    """
    meta = getattr(log, "meta", None)
    cwd = getattr(meta, "cwd", None)
    if cwd:
        return Path(cwd)
    if getattr(meta, "personal", False):
        personal = getattr(runtime, "personal_workspace", None)
        return Path(personal) if personal else None
    workspace = getattr(getattr(runtime, "settings", None), "workspace", None)
    return Path(workspace) if workspace else None
