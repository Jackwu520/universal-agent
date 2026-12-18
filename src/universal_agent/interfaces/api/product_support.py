"""FE-04 产品接口层的共享支撑：请求上下文、回环校验、错误映射、脱敏与通知历史。

这里只放**产品接口层自己的**东西，不复制任何业务规则：

- 任务相位、目标状态机、审批裁决、记忆读写仍全部由既有服务给出；
- 通知历史是进程内的有界环形缓冲（不是第二套通知存储，也不落盘）；
- 事件名只在产品层定义，转发给 `/notices` 的帧形如 `{"type": 事件名, "data": ...}`。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, Request

# 产品层事件名（经 Runtime.notice_bus 广播，由 /notices 转发给前端）。
EVENT_APPROVAL_REQUESTED = "task/approval-requested"
EVENT_APPROVAL_DECIDED = "task/approval-decided"
EVENT_TASK_CHANGED = "task/changed"
EVENT_SCHEDULE_CHANGED = "schedule/changed"

# 通知流订阅的事件集合（`/notices` 的转发白名单）。
NOTICE_STREAM_EVENTS: tuple[str, ...] = (
    "agent/notice",
    EVENT_APPROVAL_REQUESTED,
    EVENT_APPROVAL_DECIDED,
    EVENT_TASK_CHANGED,
    EVENT_SCHEDULE_CHANGED,
)

_LOOPBACK_HOSTS = frozenset({"localhost"})


@dataclass
class ApiDeps:
    """路由模块从 `create_app` 拿到的依赖袋。

    路由模块不 import `app`（循环依赖），所有对 `AppState` / 常驻 Agent 的访问都
    通过这里注入的回调。
    """

    state: Any
    get_runtime: Callable[[], Any]
    resident: Callable[..., Awaitable[tuple[Any, Any]]]
    open_session: Callable[..., Awaitable[Any]]


class NoticeHistory:
    """进程内侧通知历史（有界环形缓冲，不落盘）。

    只记录经由产品层转发/发出的通知与结构化事件；不带任何持久化承诺，重启即清空
    （`persistent: false` 在响应里如实标注）。
    """

    def __init__(self, maxlen: int = 200) -> None:
        self._items: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._seq = 0

    def add(self, event_type: str, data: Any) -> dict[str, Any]:
        payload = data if isinstance(data, dict) else {"value": data}
        self._seq += 1
        text, source = _summarize(event_type, payload)
        record: dict[str, Any] = {
            "id": self._seq,
            "type": event_type,
            "text": text,
            "source": source,
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "session_id": payload.get("session_id"),
            "data": payload,
        }
        self._items.append(record)
        return record

    def items(self, *, since: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        records = [item for item in self._items if since is None or item["id"] > since]
        return records[-limit:]

    def last_id(self) -> int:
        return self._seq

    def clear(self) -> None:
        self._items.clear()


def _summarize(event_type: str, payload: dict[str, Any]) -> tuple[str, str]:
    """给结构化事件生成一句人话（通知中心展示用），不改动原始 `data`。"""
    if event_type == "agent/notice":
        return str(payload.get("text") or ""), str(payload.get("source") or "notice")
    if event_type == EVENT_APPROVAL_REQUESTED:
        tool = payload.get("tool") or "工具"
        danger = payload.get("danger") or ""
        must = "（必须逐次确认）" if payload.get("must_confirm") else ""
        return f"工具 {tool} 请求授权{(' · ' + str(danger)) if danger else ''}{must}", "approval"
    if event_type == EVENT_APPROVAL_DECIDED:
        tool = payload.get("tool") or "工具"
        approved = payload.get("approved")
        by = payload.get("by")
        verdict = "已允许" if approved else ("已拒绝" if by == "user" else "已超时/取消")
        return f"工具 {tool} 的授权请求{verdict}", "approval"
    if event_type == EVENT_TASK_CHANGED:
        message = payload.get("message")
        if isinstance(message, str) and message:
            return message, "task"
        status = payload.get("task_status") or ""
        return f"任务状态更新：{status or 'changed'}", "task"
    if event_type == EVENT_SCHEDULE_CHANGED:
        return (
            f"调度 {payload.get('schedule_id') or ''} 状态变更：{payload.get('status') or ''}",
            "schedule",
        )
    return event_type, "event"


_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


def emit_product_event(state: Any, event_type: str, data: dict[str, Any]) -> None:
    """记录到进程内历史并通过 Runtime 通知总线广播（不新造广播机制）。"""
    history = getattr(state, "notice_history", None)
    if isinstance(history, NoticeHistory):
        history.add(event_type, data)
    runtime = getattr(state, "runtime", None)
    if runtime is None:
        return
    bus = getattr(runtime, "notice_bus", None)
    if bus is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(bus.emit(event_type, data))
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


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


def feature_unavailable(feature: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={"code": "FEATURE_UNAVAILABLE", "feature": feature, "message": message},
    )


def error_conflict(
    code: str,
    message: str,
    *,
    current_goal_id: str | None = None,
    current_revision: int | None = None,
) -> HTTPException:
    detail: dict[str, Any] = {"code": code, "message": message}
    if current_goal_id is not None:
        detail["current_goal_id"] = current_goal_id
    if current_revision is not None:
        detail["current_revision"] = current_revision
    return HTTPException(status_code=409, detail=detail)


def error_bad_request(code: str, message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"code": code, "message": message})


# —— 敏感参数脱敏 ——

_SENSITIVE_HINTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "cookie",
    "private_key",
    "session_header",
)
_SENSITIVE_EXACT = frozenset(
    {
        "key",
        "access_key",
        "accesskey",
        "secret_key",
        "secretkey",
        "auth",
        "bearer",
        "pass",
        "pwd",
    }
)
# 含 "token" 字样但并非凭据的计数参数：不脱敏（否则工具参数里的 max_tokens 不可读）
_SENSITIVE_SAFE = frozenset(
    {
        "max_tokens",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cached_tokens",
        "input_tokens",
        "output_tokens",
        "tokens",
    }
)
_REDACTED = "[REDACTED]"


def _is_sensitive_key(key: str) -> bool:
    lowered = key.strip().lower()
    if lowered in _SENSITIVE_SAFE:
        return False
    if lowered in _SENSITIVE_EXACT:
        return True
    return any(hint in lowered for hint in _SENSITIVE_HINTS)


def redact_value(value: Any, *, _depth: int = 0) -> Any:
    """递归脱敏：键命中敏感词时把值替换为固定占位符，保留结构供界面展示。"""
    if _depth > 12:
        return "…"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            text_key = str(key)
            if _is_sensitive_key(text_key):
                result[text_key] = _REDACTED
            else:
                result[text_key] = redact_value(item, _depth=_depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [redact_value(item, _depth=_depth + 1) for item in value]
    if isinstance(value, str) and len(value) > 4_000:
        return value[:4_000] + "…"
    return value


# —— 通用序列化 ——


def iso_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def iso_ts(value: Any) -> Any:
    """把事件/记录时间字段安全转成 ISO 字符串（None 保持 None，非时间对象转 str）。"""
    if value is None:
        return None
    iso = getattr(value, "isoformat", None)
    if callable(iso):
        return iso()
    return str(value)


def dumps_safe(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def http_error_from_exception(exc: Exception) -> HTTPException:
    """把服务层异常翻成 HTTP 错误（仅用于产品层新增路由）。"""
    code = getattr(getattr(exc, "code", None), "value", None) or type(exc).__name__
    message = str(exc) or type(exc).__name__
    return error_bad_request(str(code), message)


__all__ = [
    "EVENT_APPROVAL_DECIDED",
    "EVENT_APPROVAL_REQUESTED",
    "EVENT_SCHEDULE_CHANGED",
    "EVENT_TASK_CHANGED",
    "NOTICE_STREAM_EVENTS",
    "ApiDeps",
    "NoticeHistory",
    "dumps_safe",
    "emit_product_event",
    "error_bad_request",
    "error_conflict",
    "feature_unavailable",
    "http_error_from_exception",
    "is_loopback_host",
    "iso_now",
    "iso_ts",
    "redact_value",
    "require_loopback",
]
