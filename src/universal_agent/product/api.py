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
import base64
import contextlib
import json
import mimetypes
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal, cast

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from universal_agent.execution.local import ExecError, Workspace
from universal_agent.kernel.cancel import CancelCause
from universal_agent.kernel.errors import SessionError
from universal_agent.kernel.events import TypedEventBus
from universal_agent.kernel.ids import SessionId
from universal_agent.observability.metrics import SessionMetrics
from universal_agent.policy.permission import ApprovalOutcome, ApprovalRequest, PermissionMode
from universal_agent.product.config import Settings
from universal_agent.product.runtime import Runtime
from universal_agent.runtime.events import (
    EVENT_ASSISTANT,
    EVENT_CHUNK,
    EVENT_COMPACTED,
    EVENT_STEP_START,
    EVENT_TOOL_FINISH,
    EVENT_TOOL_START,
    EVENT_TURN_END,
    EVENT_TURN_START,
)
from universal_agent.session.projection import latest_todos
from universal_agent.tools.types import ActionStatus
from universal_agent.worlds.home.model import EntityType, HomeError

# 广播事件名 → 前端可判断的类型标签。顺序无关，只是把"有哪些事件"集中声明一次。
_STREAM_EVENTS = (
    EVENT_TURN_START,
    EVENT_COMPACTED,
    EVENT_STEP_START,
    EVENT_CHUNK,
    EVENT_ASSISTANT,
    EVENT_TOOL_START,
    EVENT_TOOL_FINISH,
    EVENT_TURN_END,
)

_TEXT_SUFFIXES = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".json", ".md", ".txt", ".toml", ".yaml", ".yml",
    ".css", ".html", ".sh", ".bat", ".ps1", ".sql", ".go", ".rs", ".java", ".c", ".h",
    ".cpp", ".ini", ".cfg", ".env", ".gitignore", ".log",
}
_MAX_PREVIEW_BYTES = 2_000_000

# 文件树里折叠这些目录：不是"看不见"，而是展开一次就能让面板卡死。
_HIDDEN_DIRS = {
    ".git", "node_modules", ".venv", "__pycache__", ".mypy_cache", ".ruff_cache",
    ".pytest_cache", "dist", ".idea", ".DS_Store",
    # 运行数据（会话 / 记忆 / spill）。文件面板是给人看项目内容的，不是浏览器的 F12。
    ".ua",
}


class NewSession(BaseModel):
    title: str | None = None


class RenameSession(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class SendMessage(BaseModel):
    text: str = Field(min_length=1)
    # 每轮显式声明权限档位，而不是读服务端那份全局配置：同一进程里可以一个会话
    # 在只读分析、另一个在全自动重构，互不影响。非法值由 pydantic 拦成 422。
    permission: PermissionMode | None = None


# 实体 id 必须形如 `light.living_room_main`：与 MqttHomeStore.topic_for 的要求一致，
# 校验挡在路由层，坏输入到不了世界层。
_ENTITY_ID_RE = re.compile(r"^[a-z]+\.[a-z0-9_]+$")


class HomeAction(BaseModel):
    """页面控制请求。动作名与世界层方法一一对应，不在 HTTP 层发明新动作。"""

    action: Literal["turn_on", "turn_off", "set_brightness"]
    parameters: dict[str, Any] = Field(default_factory=dict)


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
            # 计划单独给一份：让前端不必为了显示"做到第几步"而解析整条事件流。
            # 事件流里仍然有 `todo/update`，这份是投影，不是第二份事实。
            "todos": latest_todos(log.events),
        }

    @api.post("/sessions/{session_id}/messages")
    async def send_message(session_id: str, payload: SendMessage) -> dict[str, Any]:
        rt = get_runtime()
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(status_code=409, detail="session is already running a turn")
        async with lock:
            log = await _open(rt, session_id)
            agent = rt.agent(log, approver=state.broker, permission=payload.permission)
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

        bus = TypedEventBus()

        async def run_turn() -> Any:
            async with lock:
                # 必须在锁内加载事件流。若在锁外加载，两个并发请求会各自
                # 拿到同一份旧快照；前一个 turn 写完后，后一个仍从旧 seq
                # 继续追加，事件流出现重复 seq，整个会话再也无法读取。
                log = await _open(rt, session_id)
                agent = rt.agent(
                    log, approver=state.broker, bus=bus, permission=payload.permission
                )
                state.runners[session_id] = agent
                try:
                    agent.send(payload.text)
                    return await agent.run_turn()
                finally:
                    state.runners.pop(session_id, None)

        async def generator() -> AsyncIterator[bytes]:
            queue: asyncio.Queue[str] = asyncio.Queue()

            def forward_for(event_name: str) -> Any:
                async def forward(payload_: Any) -> None:
                    data = (
                        payload_.model_dump(mode="json")
                        if isinstance(payload_, BaseModel)
                        else payload_
                    )
                    # 帧里必须带事件名。这些 payload 之间没有共同判别字段，
                    # 前端只能靠形状猜类型——加一个字段就会静默错位。
                    frame = json.dumps(
                        {"type": event_name, "data": data}, ensure_ascii=False, default=str
                    )
                    await queue.put(f"data: {frame}\n\n")

                return forward

            unsubscribers = [bus.on(name, forward_for(name)) for name in _STREAM_EVENTS]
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
                for unsubscribe in unsubscribers:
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

    @api.patch("/sessions/{session_id}")
    async def rename_session(session_id: str, payload: RenameSession) -> dict[str, Any]:
        rt = get_runtime()
        log = await _open(rt, session_id)
        meta = log.meta.model_copy(update={"title": payload.title})
        await rt.store.update_meta(meta)
        return cast(dict[str, Any], meta.model_dump(mode="json"))

    @api.delete("/sessions/{session_id}")
    async def delete_session(session_id: str) -> dict[str, bool]:
        rt = get_runtime()
        # 正在跑的会话不能删：删除只是把目录移进 _trash，运行中的 Agent 仍持有旧路径，
        # 后续 flush 会在原地重建文件，得到一个"删了但又冒出来"的幽灵会话。
        if state.lock(session_id).locked() or session_id in state.runners:
            raise HTTPException(status_code=409, detail="session is running a turn")
        try:
            await rt.store.delete(SessionId(session_id))
        except SessionError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        state.locks.pop(session_id, None)
        return {"deleted": True}

    @api.get("/skills")
    async def skills() -> list[dict[str, Any]]:
        return [
            {
                "name": skill.name,
                "description": skill.description,
                "when": list(skill.when),
                "tools": list(skill.tools),
                "path": str(skill.path) if skill.path else None,
            }
            for skill in get_runtime().skills.all()
        ]

    @api.get("/workspace/tree")
    async def workspace_tree(path: str = ".") -> dict[str, Any]:
        rt = get_runtime()
        workspace = rt.execution.workspace
        target = _resolve_in_workspace(workspace, path)
        if not target.is_dir():
            raise HTTPException(status_code=400, detail="not a directory")
        entries: list[dict[str, Any]] = []
        for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if child.is_dir() and child.name in _HIDDEN_DIRS:
                continue
            entries.append(
                {
                    "name": child.name,
                    "path": workspace.display(child),
                    "isDir": child.is_dir(),
                    "size": child.stat().st_size if child.is_file() else None,
                }
            )
        return {"path": workspace.display(target), "entries": entries}

    @api.get("/workspace/file")
    async def workspace_file(path: str) -> dict[str, Any]:
        rt = get_runtime()
        workspace = rt.execution.workspace
        target = _resolve_in_workspace(workspace, path)
        if not target.is_file():
            raise HTTPException(status_code=404, detail="file not found")

        size = target.stat().st_size
        mime, _ = mimetypes.guess_type(target.name)
        if mime and mime.startswith("image/"):
            if size > _MAX_PREVIEW_BYTES:
                return {"kind": "too-large", "size": size, "mime": mime}
            raw = await asyncio.to_thread(target.read_bytes)
            encoded = base64.b64encode(raw).decode("ascii")
            return {
                "kind": "image",
                "mime": mime,
                "dataUrl": f"data:{mime};base64,{encoded}",
                "size": size,
            }

        if target.suffix.lower() in _TEXT_SUFFIXES or (mime and mime.startswith("text/")):
            text, truncated = await rt.execution.read_text(path, limit=200_000)
            # 用 splitlines() 而不是 count("\n")+1：后者对"以换行结尾"的文件会多算一行。
            return {
                "kind": "text",
                "content": text,
                "size": size,
                "truncated": truncated,
                "lines": len(text.splitlines()),
                "mime": mime,
            }
        return {"kind": "binary", "size": size, "mime": mime}

    # —— Virtual Home API（D-042）——
    #
    # 这组路由是 Home World 的**只读窗口 + 人工控制面**，不是第二套事实：
    # 所有实体数据都来自 `home_store.observe()` 的缓存——与 Agent 的 home_* 工具
    # 读的是同一个 MqttHomeStore 实例，所以 Agent 控制设备后页面自然同步。
    # 控制直接调用 store 的既有动作（publish → 等设备回报 → 返回真实状态），
    # 页面显示的是设备回报，不是命令回显。浏览器从头到尾不接触 MQTT。

    def get_home_store() -> Any:
        store = state.runtime.home_store if state.runtime else None
        if store is None:
            raise HTTPException(
                status_code=503,
                detail="home world 未启用（需 UA_HOME_WORLD=mqtt 且 broker 可达）",
            )
        return store

    @api.get("/api/home/entities")
    async def home_entities() -> dict[str, Any]:
        store = get_home_store()
        snapshot = store.observe()
        data = cast(dict[str, Any], snapshot.model_dump(mode="json"))
        # 最后回报时间：MqttHomeStore 有（D-042 批准的元数据），其他实现如实缺省。
        updated_at = store.updated_at() if hasattr(store, "updated_at") else {}
        data["updated_at"] = updated_at
        return data

    @api.get("/api/home/entities/{entity_id}")
    async def home_entity(entity_id: str) -> dict[str, Any]:
        if not _ENTITY_ID_RE.match(entity_id):
            raise HTTPException(status_code=400, detail=f"非法 entity_id：{entity_id!r}")
        store = get_home_store()
        entity = store.observe().find(entity_id)
        if entity is None:
            raise HTTPException(status_code=404, detail=f"未知实体 {entity_id}")
        data = cast(dict[str, Any], entity.model_dump(mode="json"))
        if hasattr(store, "updated_at"):
            data["updated_at"] = store.updated_at().get(entity_id)
        return data

    @api.get("/api/home/status")
    async def home_status() -> dict[str, Any]:
        rt = get_runtime()
        store = rt.home_store
        if store is None:
            return {
                "home_world": {"enabled": False, "kind": state.settings.home_world},
                "mqtt_connected": None,  # 无法检测就报未知，绝不根据页面可打开来推断
                "revision": 0,
                "entities": [],
            }
        snapshot = store.observe()
        counts: dict[str, int] = {}
        online = 0
        for entity in snapshot.entities:
            counts[entity.type.value] = counts.get(entity.type.value, 0) + 1
            if entity.state.available:
                online += 1
        return {
            "home_world": {"enabled": True, "kind": state.settings.home_world},
            # 只有 MqttHomeStore 能诚实报告 broker 连接；其他实现报 None（未知）。
            "mqtt_connected": store.is_connected if hasattr(store, "is_connected") else None,
            "revision": snapshot.revision,
            "counts": counts,
            "online": online,
            "total": len(snapshot.entities),
            "entities": [
                {
                    "entity_id": e.entity_id,
                    "type": e.type.value,
                    "name": e.name,
                    "available": e.state.available,
                }
                for e in snapshot.entities
            ],
        }

    @api.post("/api/home/entities/{entity_id}/actions")
    async def home_action(entity_id: str, payload: HomeAction) -> dict[str, Any]:
        if not _ENTITY_ID_RE.match(entity_id):
            raise HTTPException(status_code=400, detail=f"非法 entity_id：{entity_id!r}")
        store = get_home_store()
        entity = store.observe().find(entity_id)
        if entity is None:
            raise HTTPException(status_code=404, detail=f"未知实体 {entity_id}")

        # 动作白名单按实体类型判定——传感器天生只读，页面不提供伪造输入。
        if entity.type is not EntityType.LIGHT:
            raise HTTPException(
                status_code=405,
                detail=f"{entity.name}（{entity.type.value}）不接受控制动作",
            )
        if payload.action == "set_brightness":
            level = payload.parameters.get("brightness")
            # bool 是 int 的子类，必须先排除，否则 true 会变成亮度 1。
            if not isinstance(level, int) or isinstance(level, bool) or not 0 <= level <= 100:
                raise HTTPException(
                    status_code=422, detail="brightness 必须是 0-100 的整数"
                )

        try:
            if payload.action == "turn_on":
                result = await store.turn_on(entity_id)
            elif payload.action == "turn_off":
                result = await store.turn_off(entity_id)
            else:
                result = await store.set_brightness(entity_id, payload.parameters["brightness"])
        except HomeError as exc:
            # 世界层已经把失败分好类，HTTP 层只做翻译：TIMEOUT 是"结果未知"（504），
            # UNREACHABLE 是"到不了"（502），FAILED 是"命令本身不被接受"（409）。
            # 前端拿状态码就能给出正确的下一步提示，不用解析中文消息。
            code = {
                ActionStatus.TIMEOUT: 504,
                ActionStatus.UNREACHABLE: 502,
                ActionStatus.FAILED: 409,
            }.get(exc.status, 500)
            raise HTTPException(status_code=code, detail=f"{exc.status.value}: {exc.message}") from exc
        return {
            "action": payload.action,
            "status": "succeeded",
            "entity": result.model_dump(mode="json"),
        }

    @api.get("/api/home/stream")
    async def home_stream(request: Request) -> StreamingResponse:
        """SSE：revision 变化才推全量快照。数据源是内存缓存，轮询零网络开销。"""

        async def generator() -> AsyncIterator[bytes]:
            store = get_home_store()
            last_revision: int | None = None
            while True:
                if await request.is_disconnected():
                    break
                snapshot = store.observe()
                if snapshot.revision != last_revision:
                    last_revision = snapshot.revision
                    data = snapshot.model_dump(mode="json")
                    if hasattr(store, "updated_at"):
                        data["updated_at"] = store.updated_at()
                    frame = json.dumps(
                        {"type": "snapshot", "data": data}, ensure_ascii=False
                    )
                    yield f"data: {frame}\n\n".encode()
                else:
                    yield b": keepalive\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(generator(), media_type="text/event-stream")

    _mount_ui(api, state.settings.ui_dir)

    return api


def _mount_ui(api: FastAPI, ui_dir: Path | None) -> None:
    """把前端构建产物挂进来。未构建时静默跳过——API 不该因为缺页面而不可用。

    catch-all 必须在所有 API 路由注册之后添加，否则它会把 `/sessions` 也吃掉。
    """
    if ui_dir is None:
        return
    index = ui_dir / "index.html"
    if not index.is_file():
        return

    assets = ui_dir / "assets"
    if assets.is_dir():
        api.mount("/assets", StaticFiles(directory=assets), name="assets")

    @api.get("/{full_path:path}", include_in_schema=False)
    def spa(full_path: str) -> FileResponse:
        candidate = ui_dir / full_path
        # 只允许命中 dist 内的真实文件，避免用 `../` 读出构建目录之外的东西。
        if full_path and candidate.is_file() and candidate.resolve().is_relative_to(ui_dir.resolve()):
            return FileResponse(candidate)
        return FileResponse(index)


def _resolve_in_workspace(workspace: Workspace, path: str) -> Path:
    try:
        return workspace.resolve(path)
    except (ExecError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _open(runtime: Runtime, session_id: str) -> Any:
    try:
        return await runtime.open_session(session_id)
    except (FileNotFoundError, SessionError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


__all__ = ["ApprovalBroker", "create_app"]
