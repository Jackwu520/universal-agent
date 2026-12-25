"""API 层共享的回环守卫与会话工作区定位。

从 `support.py` / `product_support.py` / `product_views.py` 抽出重复实现，
403 文案、错误码与取值顺序保持逐字不变，只提供单一事实源。
"""

from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request

_LOOPBACK_HOSTS = frozenset({"localhost"})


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
    meta = getattr(log, "meta", None)
    cwd = getattr(meta, "cwd", None)
    if cwd:
        return Path(cwd)
    workspace = getattr(getattr(runtime, "settings", None), "workspace", None)
    return Path(workspace) if workspace else None
