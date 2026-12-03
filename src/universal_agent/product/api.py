"""HTTP API（可选依赖：`pip install -e ".[api]"`）。

三件事在这里定死，因为它们是"产品"而不是"运行时"的问题：

1. **一个 session 同时只能跑一个 turn。** 两个并发 turn 会往同一个事件流里交错写
   assistant 消息，模型下一轮看到的历史就自相矛盾。用每会话一把锁，第二个请求 409。
2. **审批走带外通道。** 工具在等人类点"允许"，HTTP 请求不能一直挂着——所以审批有独立的
   `GET/POST /approvals`，SSE 流里只推送"有人被问了"。这是 Web 端弹窗的正确形态。
3. **流式是默认。** `POST /messages` 返回完整结果只是给脚本用的便利路径；
   真实 UI 用 `/stream`，否则首字延迟等于整个 turn 的耗时。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from universal_agent.kernel.cancel import CancelCause
from universal_agent.kernel.errors import SessionError
from universal_agent.kernel.events import TypedEventBus
from universal_agent.observability.metrics import SessionMetrics
from universal_agent.policy.permission import ApprovalOutcome, ApprovalRequest
from universal_agent.product.config import Settings
from universal_agent.product.runtime import Runtime


class NewSession(BaseModel):
    title: str | None = None


class SendMessage(BaseModel):
    text: str = Field(min_length=1)


class ApprovalDecision(BaseModel):
    approved: bool
    note: str | None = None


class ApprovalBroker:
    """把"工具在等审批"变成可查询、可答复的状态。"""

    def __init__(self) -> None:
        self._pending: dict[str, asyncio.Future[ApprovalOutcome]] = {}
        self._requests: dict[str, ApprovalRequest] = {}
        self._by_session: dict[str, set[str]] = {}

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[ApprovalOutcome] = loop.create_future()
        self._pending[request.tool_call_id] = future
        self._requests[request.tool_call_id] = request
        self._by_session.setdefault(request.session_id, set()).add(request.tool_call_id)
        try:
            return await future
        finally:
            self._pending.pop(request.tool_call_id, None)
            self._requests.pop(request.tool_call_id, None)
            bucket = self._by_session.get(request.session_id)
            if bucket is not None:
                bucket.discard(request.tool_call_id)

    def pending(self, session_id: str) -> list[ApprovalRequest]:
        ids = self._by_session.get(session_id, set())
        return [self._requests[call_id] for call_id in sorted(ids) if call_id in self._requests]

    def resolve(self, call_id: str, decision: ApprovalDecision) -> bool:
        future = self._pending.get(call_id)
        if future is None or future.done():
            return False
        future.set_result(
            ApprovalOutcome(approved=decision.approved, note=decision.note or "http approval")
        )
        return True


class AppState:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.runtime: Runtime | None = None
        self.broker = ApprovalBroker()
        self.locks: dict[str, asyncio.Lock] = {}
        self.runners: dict[str, Any] = {}

    def lock(self, session_id: str) -> asyncio.Lock:
        return self.locks.setdefault(session_id, asyncio.Lock())


def create_app(settings: Settings | None = None, *, runtime: Runtime | None = None) -> FastAPI:
    state = AppState(settings or Settings.load())

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        state.runtime = runtime or await Runtime.create(state.settings)
        try:
            yield
        finally:
            await state.runtime.close()
            state.runtime = None

    api = FastAPI(title="Universal Agent", version="0.1.0", lifespan=lifespan)

    def get_runtime() -> Runtime:
        if state.runtime is None:  # pragma: no cover - lifespan 保证
            raise HTTPException(status_code=503, detail="runtime not ready")
        return state.runtime

    @api.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @api.get("/tools")
    async def tools() -> list[dict[str, Any]]:
        rt = get_runtime()
        return [
            {
                "name": name,
                "danger": str(rt.tools.require(name).danger),
                "description": rt.tools.require(name).description,
                "source": rt.tools.require(name).source,
            }
            for name in rt.tools.names
        ]

    @api.get("/sessions")
    async def list_sessions() -> list[dict[str, Any]]:
        metas = await get_runtime().list_sessions()
        return [meta.model_dump(mode="json") for meta in metas]

    @api.post("/sessions")
    async def create_session(payload: NewSession) -> dict[str, Any]:
        log = await get_runtime().new_session(title=payload.title)
        return log.meta.model_dump(mode="json")

    @api.get("/sessions/{session_id}")
    async def get_session(session_id: str) -> dict[str, Any]:
        log = await _open(get_runtime(), session_id)
        metrics = SessionMetrics.from_events(log.events)
        return {
            "meta": log.meta.model_dump(mode="json"),
            "events": [e.model_dump(mode="json", exclude_none=True) for e in log.events],
            "metrics": metrics.model_dump(mode="json"),
        }

    @api.post("/sessions/{session_id}/messages")
    async def send_message(session_id: str, payload: SendMessage) -> dict[str, Any]:
        rt = get_runtime()
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(status_code=409, detail="session is already running a turn")
        async with lock:
            log = await _open(rt, session_id)
            agent = rt.agent(log, approver=state.broker)
            state.runners[session_id] = agent
            try:
                agent.send(payload.text)
                result = await agent.run_turn()
            finally:
                state.runners.pop(session_id, None)
        if result is None:  # pragma: no cover - 输入非空必然有 turn
            raise HTTPException(status_code=500, detail="turn did not run")
        return result.model_dump(mode="json")

    @api.post("/sessions/{session_id}/stream")
    async def stream(session_id: str, payload: SendMessage, request: Request) -> StreamingResponse:
        rt = get_runtime()
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(status_code=409, detail="session is already running a turn")

        log = await _open(rt, session_id)
        bus = TypedEventBus()

        async def run_turn() -> Any:
            async with lock:
                agent = rt.agent(log, approver=state.broker, bus=bus)
                state.runners[session_id] = agent
                try:
                    agent.send(payload.text)
                    return await agent.run_turn()
                finally:
                    state.runners.pop(session_id, None)

        async def generator() -> AsyncIterator[bytes]:
            queue: asyncio.Queue[str] = asyncio.Queue()

            async def forward(payload_: Any) -> None:
                body = (
                    payload_.model_dump_json()
                    if isinstance(payload_, BaseModel)
                    else json.dumps(payload_, default=str)
                )
                await queue.put(f"data: {body}\n\n")

            unsubscribe = bus.on_any(forward)
            task = asyncio.create_task(run_turn())
            try:
                while True:
                    if await request.is_disconnected():
                        task.cancel()
                        break
                    try:
                        chunk = await asyncio.wait_for(queue.get(), timeout=0.2)
                    except TimeoutError:
                        if task.done() and queue.empty():
                            break
                        yield b": keepalive\n\n"
                        continue
                    yield chunk.encode("utf-8")
                with contextlib.suppress(BaseException):
                    await task
            finally:
                unsubscribe()
                if not task.done():
                    task.cancel()

        return StreamingResponse(generator(), media_type="text/event-stream")

    @api.post("/sessions/{session_id}/cancel")
    async def cancel(session_id: str) -> dict[str, bool]:
        agent = state.runners.get(session_id)
        if agent is None:
            return {"cancelled": False}
        agent.cancel(CancelCause.USER, reason="http cancel")
        return {"cancelled": True}

    @api.get("/sessions/{session_id}/approvals")
    async def pending_approvals(session_id: str) -> list[dict[str, Any]]:
        return [
            {
                "tool_call_id": item.tool_call_id,
                "tool": item.tool,
                "danger": str(item.danger),
                "reason": item.reason,
                "arguments": item.arguments,
            }
            for item in state.broker.pending(session_id)
        ]

    @api.post("/sessions/{session_id}/approvals/{call_id}")
    async def decide(session_id: str, call_id: str, payload: ApprovalDecision) -> JSONResponse:
        _ = session_id
        if not state.broker.resolve(call_id, payload):
            raise HTTPException(status_code=404, detail="no pending approval with that id")
        return JSONResponse({"resolved": True})

    return api


async def _open(runtime: Runtime, session_id: str) -> Any:
    try:
        return await runtime.open_session(session_id)
    except (FileNotFoundError, SessionError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


__all__ = ["ApprovalBroker", "create_app"]
