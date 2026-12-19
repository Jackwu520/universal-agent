"""LLM 请求追踪的本地管理面 API。

所有端点都要求 app.py 传入的 `_require_admin`（回环 + 管理凭据）。列表只返回摘要，
完整上下文、原始 JSON 与导出按需读取，避免一次性把大上下文渲染给前端。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response

from universal_agent.interfaces.api.product_support import ApiDeps
from universal_agent.platform.infrastructure.observability.llm_trace import LlmTraceStore


def register_llm_trace_routes(
    api: Any,
    deps: ApiDeps,
    require_admin: Callable[[Request], None],
) -> None:
    router = APIRouter()

    def store() -> LlmTraceStore:
        runtime = deps.get_runtime()
        trace = getattr(runtime, "llm_trace_store", None)
        if not isinstance(trace, LlmTraceStore):
            raise HTTPException(status_code=503, detail={"code": "LLM_TRACE_UNAVAILABLE"})
        return trace

    @router.get("/llm-trace/status")
    def status(request: Request) -> dict[str, Any]:
        require_admin(request)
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
        require_admin(request)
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
        require_admin(request)
        row = store().get(request_id)
        if row is None:
            raise HTTPException(status_code=404, detail="unknown request_id")
        return row

    @router.get("/llm-trace/requests/{request_id}/raw")
    def raw(request: Request, request_id: str) -> Response:
        require_admin(request)
        body = store().raw_json(request_id)
        if body is None:
            raise HTTPException(status_code=404, detail="unknown request_id")
        return Response(content=body, media_type="application/json")

    @router.get("/llm-trace/compare")
    def compare(
        request: Request,
        before: str = Query(min_length=1),
        after: str = Query(min_length=1),
    ) -> dict[str, Any]:
        require_admin(request)
        result = store().diff(before, after)
        if result is None:
            raise HTTPException(status_code=404, detail="unknown request_id in comparison")
        return result

    @router.get("/llm-trace/export")
    def export(request: Request, session_id: str | None = None) -> Response:
        require_admin(request)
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
