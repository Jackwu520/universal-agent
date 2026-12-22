"""LLM 请求追踪的本地管理面 API。

所有端点都要求 app.py 传入的 `_require_admin`（回环 + 管理凭据）。列表只返回摘要，
完整上下文、原始 JSON 与导出按需读取，避免一次性把大上下文渲染给前端。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from universal_agent.interfaces.api.product_support import ApiDeps
from universal_agent.kernel.errors import ErrorCode, SessionError
from universal_agent.observability.llm_trace import LlmTraceStore
from universal_agent.session.events import SessionEventType

# 上下文事件端点最多回传的近期事件数：防超长会话一次拖出全部历史。
_CONTEXT_EVENT_LIMIT = 200

_GOVERNANCE_RE = re.compile(
    r"【结果治理】\s*策略=(?P<strategy>\S+)\s+原文=(?P<original>\d+)字\s+"
    r"显示=(?P<shown>\d+)字\s+省略=(?P<omitted>\d+)字"
)


def _parse_ts(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _governance_summary(data: dict[str, Any]) -> dict[str, Any] | None:
    """从 tool/result 消息文本里识别单条结果治理标记；普通结果返回 None。"""
    message = data.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    text = ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
        # 治理标记在哪个 text part 不做假设：全量拼接后再找，避免漏识别。
        text = "\n".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    match = _GOVERNANCE_RE.search(text)
    if match is None:
        return None
    return {
        "tool_call_id": message.get("tool_call_id"),
        "is_error": bool(message.get("is_error", False)),
        "strategy": match.group("strategy"),
        "original_chars": int(match.group("original")),
        "shown_chars": int(match.group("shown")),
        "omitted_chars": int(match.group("omitted")),
    }


def _image_bytes(payload: Mapping[str, Any]) -> tuple[int, int]:
    """统计脱敏请求里图片的原始字节数（image_data_ref 自带 bytes）。

    估算口径（rows-sum）不含图片，这里单独给出总量，让面板能如实展示
    「图片开销不计入估算」。无法量化的引用不计入，宁缺勿猜。
    """
    total = 0
    count = 0
    messages = payload.get("messages")
    if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)):
        return 0, 0
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        content = message.get("content")
        if not isinstance(content, Sequence) or isinstance(content, (str, bytes)):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            image_url = part.get("image_url")
            if not isinstance(image_url, dict):
                continue
            url = image_url.get("url")
            if isinstance(url, dict) and url.get("kind") == "image_data_ref":
                size = url.get("bytes")
                if isinstance(size, int) and size > 0:
                    total += size
                    count += 1
    return total, count


def register_llm_trace_routes(
    api: Any,
    deps: ApiDeps,
    require_admin: Callable[[Request], None],
) -> None:
    # R07：统一走 app.py 传入的 `_require_admin` 依赖，不再在各处理函数里手写守卫。
    router = APIRouter(dependencies=[Depends(require_admin)])

    def store() -> LlmTraceStore:
        runtime = deps.get_runtime()
        trace = getattr(runtime, "llm_trace_store", None)
        if not isinstance(trace, LlmTraceStore):
            raise HTTPException(status_code=503, detail={"code": "LLM_TRACE_UNAVAILABLE"})
        return trace

    @router.get("/llm-trace/status")
    def status(request: Request) -> dict[str, Any]:
        return store().status()

    @router.get("/llm-trace/requests")
    def list_requests(
        request: Request,
        session_id: str | None = None,
        role: str | None = None,
        turn_id: int | None = None,
        step_id: int | None = None,
        task_id: str | None = None,
        retry_group: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        return store().list_requests(
            session_id=session_id,
            role=role,
            turn_id=turn_id,
            step_id=step_id,
            task_id=task_id,
            retry_group=retry_group,
            limit=limit,
            offset=offset,
        )

    @router.get("/llm-trace/requests/{request_id}")
    def detail(request: Request, request_id: str) -> dict[str, Any]:
        row = store().get(request_id)
        if row is None:
            raise HTTPException(status_code=404, detail="unknown request_id")
        return row

    @router.get("/llm-trace/requests/{request_id}/raw")
    def raw(request: Request, request_id: str) -> Response:
        body = store().raw_json(request_id)
        if body is None:
            raise HTTPException(status_code=404, detail="unknown request_id")
        return Response(content=body, media_type="application/json")

    @router.get("/llm-trace/requests/{request_id}/context-events")
    async def context_events(request: Request, request_id: str) -> dict[str, Any]:
        """把这条请求放进会话时间线：压缩 / 裁剪 / 单条结果治理事件 + 图片字节开销。

        只读 join：追踪记录提供 session_id 与 started_at，会话日志提供事件流，
        两边都不落任何新数据。会话日志缺失（老会话/已清理）时返回空事件列表，
        由前端展示「未知」，不猜测。
        """
        row = store().get(request_id)
        if row is None:
            raise HTTPException(status_code=404, detail="unknown request_id")
        session_id = row.get("session_id")
        runtime = deps.get_runtime()
        session_store = getattr(runtime, "store", None)
        raw_events: list[Any] = []
        session_log_error: str | None = None
        if session_id and session_store is not None and hasattr(session_store, "load"):
            try:
                raw_events = await session_store.load(session_id)
            except SessionError as exc:
                if exc.code == ErrorCode.SESSION_NOT_FOUND:
                    pass  # 老会话/已清理：按无事件呈现，不猜测
                else:  # 损坏/断序日志：如实上报，不伪装成"没有事件"
                    session_log_error = f"session log read failed: {exc.code}"
            except Exception:
                session_log_error = "session log read failed"

        started_at = _parse_ts(row.get("started_at"))
        events: list[dict[str, Any]] = []
        for ev in raw_events:
            etype = str(ev.type)
            data = ev.data if isinstance(ev.data, dict) else {}
            if etype == str(SessionEventType.COMPACTION):
                kind = "compaction"
                summary = {
                    "start_seq": data.get("start_seq"),
                    "end_seq": data.get("end_seq"),
                    "before_chars": data.get("before_chars"),
                    "after_chars": data.get("after_chars"),
                    "model": data.get("model"),
                    "provider": data.get("provider"),
                    "degraded": bool(data.get("degraded", False)),
                    "task_id": data.get("task_id"),
                }
            elif etype == str(SessionEventType.CONTEXT_TRIMMED):
                kind = "context_trimmed"
                summary = {
                    "start_seq": data.get("start_seq"),
                    "end_seq": data.get("end_seq"),
                    "before_chars": data.get("before_chars"),
                    "units": data.get("units"),
                    "reason": data.get("reason"),
                }
            elif etype == "tool/result":
                parsed = _governance_summary(data)
                if parsed is None:  # 普通工具结果不属于上下文事件
                    continue
                kind = "result_governance"
                summary = parsed
            else:
                continue
            events.append(
                {
                    "seq": ev.seq,
                    "ts": ev.ts.isoformat(),
                    "kind": kind,
                    "before_request": bool(started_at is None or ev.ts <= started_at),
                    "summary": summary,
                }
            )
        events.sort(key=lambda item: item["seq"])
        if len(events) > _CONTEXT_EVENT_LIMIT:  # 只留最近的，日志不重复存储
            events = events[-_CONTEXT_EVENT_LIMIT:]
        image_bytes_total, image_count = _image_bytes(row.get("request") or {})
        return {
            "request_id": request_id,
            "session_id": session_id,
            "turn_id": row.get("turn_id"),
            "step_id": row.get("step_id"),
            "image_bytes_total": image_bytes_total,
            "image_count": image_count,
            "session_log_error": session_log_error,
            "events": events,
        }

    @router.get("/llm-trace/compare")
    def compare(
        request: Request,
        before: str = Query(min_length=1),
        after: str = Query(min_length=1),
    ) -> dict[str, Any]:
        result = store().diff(before, after)
        if result is None:
            raise HTTPException(status_code=404, detail="unknown request_id in comparison")
        return result

    @router.get("/llm-trace/export")
    def export(request: Request, session_id: str | None = None) -> Response:
        body = store().export(session_id=session_id)
        return Response(
            content=body,
            media_type="application/json",
            headers={
                "Content-Disposition": 'attachment; filename="llm-trace.json"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    api.include_router(router)


__all__ = ["register_llm_trace_routes"]
