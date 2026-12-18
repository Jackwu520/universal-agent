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
import ipaddress
import json
import mimetypes
import re
from collections import OrderedDict
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from universal_agent.agent.context.session import commands
from universal_agent.agent.context.session.goal import SessionGoalService, fold_goal
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.projection import goal_of, latest_todos
from universal_agent.agent.intelligence.routing.registry import LlmRegistry
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.exceptions.errors import ConfigError, SessionError
from universal_agent.agent.kernel.types.cancel import CancelCause
from universal_agent.agent.kernel.types.goal import (
    AcceptanceCondition,
    GoalAction,
    GoalError,
    GoalOrigin,
    GoalPhase,
    GoalStaleError,
    VerificationSource,
    VerificationState,
)
from universal_agent.agent.kernel.types.ids import SessionId
from universal_agent.agent.runtime.agent.inbox import InboxKind
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentStatus
from universal_agent.agent.runtime.state.events import (
    EVENT_ASSISTANT,
    EVENT_CHUNK,
    EVENT_COMPACTED,
    EVENT_DRIFT,
    EVENT_NOTICE,
    EVENT_STEP_START,
    EVENT_TOOL_FINISH,
    EVENT_TOOL_START,
    EVENT_TURN_END,
    EVENT_TURN_START,
    NoticeRaised,
)
from universal_agent.agent.runtime.task.driver import assess_task
from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.worlds.home.model import EntityType, HomeError
from universal_agent.interfaces.api.product_support import (
    EVENT_APPROVAL_DECIDED,
    EVENT_APPROVAL_REQUESTED,
    NOTICE_STREAM_EVENTS,
    ApiDeps,
    NoticeHistory,
    emit_product_event,
)
from universal_agent.interfaces.api.product_views import (
    approval_payload,
    recovery_view,
    sanitize_event_data,
    settings_with_budget,
    task_projection,
)
from universal_agent.interfaces.api.routes_memory import register_memory_routes
from universal_agent.interfaces.api.routes_ops import register_ops_routes
from universal_agent.interfaces.api.routes_tasks import register_task_routes
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.bootstrap.persistent import (
    PersistentTaskDriver,
    RoundBody,
)
from universal_agent.platform.configuration.config import (
    Settings,
    refresh_model_budget,
    update_env_file,
)
from universal_agent.platform.infrastructure.execution.local import ExecError, Workspace
from universal_agent.platform.infrastructure.observability.metrics import SessionMetrics
from universal_agent.security.policy.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    PermissionMode,
)

# `/stream` 中从**落盘会话事件**转发的白名单（不入 Runtime 广播总线，由流内轮询补帧）。
# 只转发产品可见的事件类型，不把内部诊断（如 `step/end`、`tool/call` 原始载荷）原样暴露。
_SESSION_EVENT_FRAMES = frozenset(
    {
        "goal/change",
        "todo/update",
        "approval/asked",
        "approval/decided",
        "developer/message",
        "task/lifecycle",
        "task/memory",
        "context/diagnostic",
    }
)

# 广播事件名 → 前端可判断的类型标签。顺序无关，只是把"有哪些事件"集中声明一次。
_STREAM_EVENTS = (
    EVENT_TURN_START,
    EVENT_COMPACTED,
    EVENT_STEP_START,
    EVENT_CHUNK,
    EVENT_ASSISTANT,
    EVENT_TOOL_START,
    EVENT_TOOL_FINISH,
    # 漂移提醒要推给前端：模型被纠正了，人得知道它刚才跑偏过。
    EVENT_DRIFT,
    # 命令结果是"给人看的一句话"，不落盘，只能靠这条广播抵达界面。
    EVENT_NOTICE,
    EVENT_TURN_END,
)

_TEXT_SUFFIXES = {
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".json",
    ".md",
    ".txt",
    ".toml",
    ".yaml",
    ".yml",
    ".css",
    ".html",
    ".sh",
    ".bat",
    ".ps1",
    ".sql",
    ".go",
    ".rs",
    ".java",
    ".c",
    ".h",
    ".cpp",
    ".ini",
    ".cfg",
    ".env",
    ".gitignore",
    ".log",
}
_MAX_PREVIEW_BYTES = 2_000_000

# 常驻 Agent 的个数上限。每个都持有一份事件流与一个工具注册表；超过就淘汰最久没用的
# 空闲会话（正在跑 turn 的不淘汰，见 `_evict_residents`）。
_MAX_RESIDENTS = 32

# 文件树里折叠这些目录：不是"看不见"，而是展开一次就能让面板卡死。
_HIDDEN_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "dist",
    ".idea",
    ".DS_Store",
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
    # 每轮的步数上限。默认 None = 用服务端配置（24 步）。
    # 存在的理由是**通道的耐心不一样**：终端里等 24 步无所谓，电话里没人等得住——
    # 语音实测一个"去翻源码找答案"的 turn 走了 15 步、花了 150 秒。而步数是
    # 每个 turn 的属性，不是进程的属性，所以它跟着请求走，不跟着配置走。
    max_steps: int | None = Field(default=None, ge=1, le=100)


class ConfirmCompletion(BaseModel):
    """人工确认完成请求体。

    必须精确指明被确认的目标 `goal_id` 与修订 `revision`（CAS）：会话目标变了或
    版本已推进时返回明确冲突，不修改任何状态。`note` 只用于审计说明，不改目标本身。
    """

    goal_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1)
    note: str | None = Field(default=None, max_length=500)


class CreateGoalRequest(BaseModel):
    """用户/可信入口创建目标并（可选）设定权威验收条件。"""

    objective: str = Field(min_length=1, max_length=2_000)
    max_rounds: int | None = Field(default=None, ge=1, le=1_000)
    conditions: list[AcceptanceCondition] = Field(default_factory=list, max_length=20)
    source: str = Field(default="user:api", max_length=120)
    note: str | None = Field(default=None, max_length=500)


class AmendGoalRequest(BaseModel):
    """用户/可信入口修改目标定义或权威验收条件（版本更新 + 作废旧核验结论）。"""

    goal_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1)
    objective: str | None = Field(default=None, max_length=2_000)
    max_rounds: int | None = Field(default=None, ge=1, le=1_000)
    conditions: list[AcceptanceCondition] | None = Field(default=None, max_length=20)
    source: str = Field(default="user:api", max_length=120)
    note: str | None = Field(default=None, max_length=500)


class InboxText(BaseModel):
    """`/steer` 与 `/inject` 的请求体。

    刻意不复用 `SendMessage`：那里面有 `permission` 与 `max_steps`，而插话**不启动
    turn**，这两个字段没有意义。给了也不会生效的字段，比不给更容易误导人。
    """

    text: str = Field(min_length=1)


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


class WorldToggle(BaseModel):
    """切换一组能力的开关（手机 / 家居 / 某个 MCP server）。"""

    enabled: bool


class WorkspaceSwitchRequest(BaseModel):
    path: str = Field(min_length=1)


class SettingsPatch(BaseModel):
    """前端设置页可改的字段。`api_key` 留空表示不改——掩码回显不能当新值写回去。"""

    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None
    provider: str | None = None
    session_header: str | None = None
    usage_schema: str | None = None
    timeout: float | None = None
    max_tokens: int | None = None
    images: bool | None = None
    # C1-C/M24：上下文窗口与输出/余量预算。None = 不改；非法值由配置校验拒绝（400）。
    context_window: int | None = None
    max_output_tokens: int | None = None
    safety_margin_tokens: int | None = None


class ApprovalBroker:
    """把"工具在等审批"变成可查询、可答复的状态（带产品元信息与事件推送）。"""

    def __init__(self) -> None:
        self._pending: dict[str, asyncio.Future[ApprovalOutcome]] = {}
        self._requests: dict[str, ApprovalRequest] = {}
        self._by_session: dict[str, set[str]] = {}
        self._meta: dict[str, dict[str, Any]] = {}
        # 由 create_app 装配：通知总线 + 审批超时秒数（与执行器同一份配置）。
        self._emit: Any = None
        self._timeout_s: float = 300.0

    def bind(
        self,
        *,
        timeout_s: float,
        emit: Any | None = None,
    ) -> None:
        self._timeout_s = float(timeout_s)
        self._emit = emit

    def _notify(self, event_type: str, data: dict[str, Any]) -> None:
        emit = self._emit
        if emit is None:
            return
        try:
            emit(event_type, data)
        except Exception:  # pragma: no cover - 推送失败不影响审批本身
            pass

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[ApprovalOutcome] = loop.create_future()
        now = datetime.now(UTC)
        must_confirm = bool(getattr(request, "must_confirm", False))
        meta = {
            "requested_at": now.isoformat(timespec="seconds"),
            "timeout_at": (now + timedelta(seconds=self._timeout_s)).isoformat(timespec="seconds"),
            "must_confirm": must_confirm,
            # 只有后端明确允许记忆授权（非强制逐次确认）才允许"本会话全部允许"。
            "rememberable": not must_confirm,
        }
        self._pending[request.tool_call_id] = future
        self._requests[request.tool_call_id] = request
        self._meta[request.tool_call_id] = meta
        self._by_session.setdefault(request.session_id, set()).add(request.tool_call_id)
        self._notify(
            EVENT_APPROVAL_REQUESTED,
            approval_payload(request, meta),
        )
        try:
            outcome = await future
        except asyncio.CancelledError:
            # 执行器超时（wait_for）或轮次取消：审批生命周期结束，明确通知界面关闭弹窗。
            decided: dict[str, Any] = {
                "session_id": request.session_id,
                "approval_id": request.tool_call_id,
                "tool_call_id": request.tool_call_id,
                "tool": request.tool,
                "approved": False,
                "note": "cancelled or timed out",
                "by": "timeout",
                "decided_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            self._cleanup(request.tool_call_id, request.session_id)
            self._notify(EVENT_APPROVAL_DECIDED, decided)
            raise
        except BaseException:
            self._cleanup(request.tool_call_id, request.session_id)
            raise
        decided = {
            "session_id": request.session_id,
            "approval_id": request.tool_call_id,
            "tool_call_id": request.tool_call_id,
            "tool": request.tool,
            "approved": outcome.approved,
            "note": outcome.note,
            "by": "user",
            "decided_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        self._cleanup(request.tool_call_id, request.session_id)
        self._notify(EVENT_APPROVAL_DECIDED, decided)
        return outcome

    def _cleanup(self, call_id: str, session_id: str) -> None:
        self._pending.pop(call_id, None)
        self._requests.pop(call_id, None)
        self._meta.pop(call_id, None)
        bucket = self._by_session.get(session_id)
        if bucket is not None:
            bucket.discard(call_id)

    def pending(self, session_id: str) -> list[ApprovalRequest]:
        ids = self._by_session.get(session_id, set())
        return [self._requests[call_id] for call_id in sorted(ids) if call_id in self._requests]

    def pending_meta(self, call_id: str) -> dict[str, Any] | None:
        return self._meta.get(call_id)

    def pending_payloads(self, session_id: str) -> list[dict[str, Any]]:
        return [
            approval_payload(item, self._meta.get(item.tool_call_id))
            for item in self.pending(session_id)
        ]

    def all_pending_payloads(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for session_id in sorted(self._by_session):
            result.extend(self.pending_payloads(session_id))
        return result

    def resolve(self, call_id: str, decision: ApprovalDecision) -> bool:
        future = self._pending.get(call_id)
        if future is None or future.done():
            return False
        future.set_result(
            ApprovalOutcome(approved=decision.approved, note=decision.note or "http approval")
        )
        return True

    def resolve_for_session(self, session_id: str, call_id: str, decision: Any) -> bool:
        """按会话绑定答复：跨会话的 call_id 不得被另一个会话的请求放行。"""
        request = self._requests.get(call_id)
        if request is None or request.session_id != session_id:
            return False
        return self.resolve(call_id, decision)

    def reject_for_session(self, session_id: str, call_id: str, *, note: str = "") -> bool:
        """按会话绑定拒绝（用于取消任务时清掉该会话的待审批请求）。"""
        request = self._requests.get(call_id)
        if request is None or request.session_id != session_id:
            return False
        future = self._pending.get(call_id)
        if future is None or future.done():
            return False
        future.set_result(ApprovalOutcome(approved=False, note=note or "rejected"))
        return True


class AppState:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.runtime: Runtime | None = None
        self.broker = ApprovalBroker()
        # 进程内通知历史（有界，不落盘）：只服务通知中心回看，不是第二套通知存储。
        self.notice_history = NoticeHistory()
        # 通知中心已读游标（进程内偏好，不落盘；重启后归零）。
        self.notice_ack_id = 0
        self.locks: dict[str, asyncio.Lock] = {}
        # 常驻 Agent 的**创建**互斥，与 `locks`（一轮一条）刻意分开：
        # `/messages` 与 `/stream` 已经持有 turn 锁再进来，若复用同一把锁就是自己等
        # 自己（asyncio.Lock 不可重入）。而 `/inject` 根本不持 turn 锁，它同样会建
        # 常驻 Agent——两条路要在"建"这一步串起来，才能保证只有一个写入者。
        self.create_locks: dict[str, asyncio.Lock] = {}
        self.runners: dict[str, Agent] = {}
        # 常驻 Agent：session_id → (log, agent)。**log 必须一起缓存**，原因见 `_resident`。
        self.residents: OrderedDict[str, tuple[SessionLog, Agent]] = OrderedDict()
        # 装配换过（目前只有换工作区）但当时**正在跑 turn** 的会话。它们的 Agent 已经
        # 不该再用，可中途换写入者会让事件流出现重复 seq，所以只能等它空闲下来。
        self.stale: set[str] = set()
        # 持续任务驱动（服务生命周期内存在）。关闭 `task_driver` 时为 None。
        self.driver: PersistentTaskDriver | None = None

    def lock(self, session_id: str) -> asyncio.Lock:
        return self.locks.setdefault(session_id, asyncio.Lock())

    def create_lock(self, session_id: str) -> asyncio.Lock:
        return self.create_locks.setdefault(session_id, asyncio.Lock())


def create_app(settings: Settings | None = None, *, runtime: Runtime | None = None) -> FastAPI:
    state = AppState(settings or Settings.load())

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        state.runtime = runtime or await Runtime.create(state.settings)
        # 审批事件推送 + 元信息登记（超时与执行器读同一份 approval_timeout_s）。
        state.broker.bind(
            timeout_s=state.settings.approval_timeout_s,
            emit=lambda event_type, data: emit_product_event(state, event_type, data),
        )

        # 进程内通知历史：把 Runtime 通知总线上的 agent/notice 记进有界缓冲（不落盘）。
        async def _record_notice(payload_: Any) -> None:
            data = payload_.model_dump(mode="json") if isinstance(payload_, BaseModel) else payload_
            if isinstance(data, dict):
                state.notice_history.add(EVENT_NOTICE, data)

        unsubscribe_notice = state.runtime.notice_bus.on(EVENT_NOTICE, _record_notice)
        # 主动提醒：服务启动即开始轮询。用户不发消息时也能到点触发。
        if state.runtime.reminders is not None:
            state.runtime.reminders.start()
        # 持续任务驱动：服务在线时，active 目标的会话由后台续跑；用户发消息与该
        # 轮次共用每会话锁，不会出现两个执行者。
        if state.settings.task_driver:
            state.driver = PersistentTaskDriver(
                state.runtime,
                _ApiTaskHost(state),
                poll_interval_s=state.settings.task_driver_poll_s,
                max_concurrent_rounds=state.settings.task_driver_max_concurrent,
            )
            state.driver.start()
        try:
            yield
        finally:
            unsubscribe_notice()
            # 先停驱动（取消在途轮次、目标保留 active），再关运行时资源。
            if state.driver is not None:
                await state.driver.stop()
                state.driver = None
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

    @api.get("/notices")
    async def notices(request: Request) -> StreamingResponse:
        """会话外的通知长连接（主动提醒 / 命令结果 / 错误）。

        与 `/stream` 的区别：`/stream` 绑定某次发消息，用户不发消息时连接不存在；
        `/notices` 常驻订阅 Runtime 的通知总线，因此到点提醒能推给空闲的前端。
        帧格式与 `/stream` 一致（`{"type": "agent/notice", "data": {...}}`），前端可复用。
        """
        rt = get_runtime()

        async def generator() -> AsyncIterator[bytes]:
            queue: asyncio.Queue[str] = asyncio.Queue()

            def forward_for(event_type: str) -> Any:
                async def forward(payload_: Any) -> None:
                    data = (
                        payload_.model_dump(mode="json")
                        if isinstance(payload_, BaseModel)
                        else payload_
                    )
                    frame = json.dumps(
                        {"type": event_type, "data": data}, ensure_ascii=False, default=str
                    )
                    await queue.put(f"data: {frame}\n\n")

                return forward

            unsubscribers = [
                rt.notice_bus.on(name, forward_for(name)) for name in NOTICE_STREAM_EVENTS
            ]
            try:
                while True:
                    try:
                        chunk = await asyncio.wait_for(queue.get(), timeout=5.0)
                    except TimeoutError:
                        if await request.is_disconnected():
                            break
                        yield b": keepalive\n\n"
                        continue
                    yield chunk.encode("utf-8")
            finally:
                for unsubscribe in unsubscribers:
                    unsubscribe()

        return StreamingResponse(generator(), media_type="text/event-stream")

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

    @api.get("/usage")
    async def usage() -> dict[str, Any]:
        """provider 额度（拉取）+ 本地实际消耗（会话事件汇总）。"""
        return await get_runtime().usage_view()

    @api.get("/settings")
    async def get_settings() -> dict[str, Any]:
        """当前生效的 LLM 配置。密钥只回掩码，完整值不进响应与日志。

        函数名不叫 `settings`：那会遮住 `create_app(settings)` 的参数，
        于是所有用到参数的闭包都拿到一个函数——mypy 也会报 no-redef。
        """
        return settings_with_budget(get_runtime())

    @api.patch("/settings")
    async def patch_settings(payload: SettingsPatch) -> dict[str, Any]:
        """改配置并立即重建 provider——下一轮对话就用新值，不用重启。"""
        rt = get_runtime()
        path = rt.settings.env_file
        if path is None:
            raise HTTPException(status_code=400, detail="这个实例没有可写的 .env")

        mapping = {
            "base_url": "UA_LLM_BASE_URL",
            "api_key": "UA_LLM_API_KEY",
            "model": "UA_LLM_MODEL",
            "provider": "UA_LLM_PROVIDER",
            "session_header": "UA_LLM_SESSION_HEADER",
            "usage_schema": "UA_LLM_USAGE_SCHEMA",
            "timeout": "UA_LLM_TIMEOUT",
            "max_tokens": "UA_LLM_MAX_TOKENS",
            "images": "UA_LLM_IMAGES",
            "context_window": "UA_LLM_CONTEXT_WINDOW",
            "max_output_tokens": "UA_LLM_MAX_OUTPUT_TOKENS",
            "safety_margin_tokens": "UA_LLM_SAFETY_MARGIN_TOKENS",
        }
        updates: dict[str, str] = {}
        for field, env_key in mapping.items():
            value = getattr(payload, field)
            if value is None:
                continue
            if field == "images":
                updates[env_key] = "1" if value else "0"
            else:
                updates[env_key] = str(value)

        # 先拿合并后的 env 试装一次，失败就不写盘——避免把一份坏配置存下来。
        # 预算重算也要一起试：窗口 / 输出 / 余量非法时 `refresh_model_budget` 抛
        # ConfigError，若不在这里拦住，坏值会先写进 `.env` 再在 reload 时 500。
        candidate = {**rt._llm_env(), **updates}
        try:
            LlmRegistry.from_env(candidate)
            refresh_model_budget(rt.settings, candidate)
        except (ConfigError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        update_env_file(path, updates)
        rt.reload_llm(candidate)
        return settings_with_budget(rt)

    @api.get("/worlds")
    async def worlds() -> list[dict[str, Any]]:
        """可开关的能力组。前端用它画开关，不自己拼工具清单。"""
        return get_runtime().world_status()

    @api.post("/worlds/{name}")
    async def set_world(name: str, payload: WorldToggle) -> dict[str, Any]:
        """整体开关一组工具。对**下一轮**生效，不打断正在跑的这一轮。"""
        try:
            return get_runtime().set_world_enabled(name, payload.enabled)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            # 缺配置导致这一组装不起来：409 而不是 400——请求本身没问题，是环境不满足。
            raise HTTPException(status_code=409, detail=str(exc)) from exc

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
        rt = get_runtime()
        log = await _open(rt, session_id)
        metrics = SessionMetrics.from_events(log.events)
        assessment = assess_task(log.events, workspace=_session_workspace(log, rt))
        return {
            "meta": log.meta.model_dump(mode="json"),
            "events": [e.model_dump(mode="json", exclude_none=True) for e in log.events],
            "metrics": metrics.model_dump(mode="json"),
            # 计划单独给一份：让前端不必为了显示"做到第几步"而解析整条事件流。
            # 事件流里仍然有 `todo/update`，这份是投影，不是第二份事实。
            "todos": latest_todos(log.events),
            # 目标同理：前端要显示"这次到底在做什么"，不该去解析事件流。
            # 这里只给投影，写操作一律走模型工具，界面不提供改目标的入口。
            # `verification` 字段随目标快照一起返回：未通过核验的完成声明不能被展示成
            # "已完成"。
            "goal": goal_of(log.events),
            # 任务相位投影：区分 `complete`（核验通过）与 `unverified`（仅有完成声明）；
            # 同时带目标 ID/修订、轮次、核验结论与证据，供任务中心直接渲染。
            "task": task_projection(log, rt, assessment),
            # 恢复诊断：中断原因、未定论工具调用、可采取的恢复动作。
            "recovery": recovery_view(log, rt, assessment),
            # 该会话当前待审批请求（含完整元信息、参数脱敏）。
            "pending_approvals": state.broker.pending_payloads(session_id),
        }

    @api.post("/sessions/{session_id}/goal")
    async def create_goal(
        session_id: str, payload: CreateGoalRequest, request: Request
    ) -> dict[str, Any]:
        """用户/可信入口创建目标（可同时提供权威验收条件与来源/备注）。

        这是唯一能写入权威验收条件的入口之一（另一个是修改端点）；模型工具
        `update_goal` 无法提供验收条件。只接受本机回环请求（本部署无身份鉴权，
        回环限制不等于身份鉴权，仅用于降低误暴露风险）。
        """
        _require_loopback_client(request)
        rt = get_runtime()
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(status_code=409, detail="session is already running a turn")
        async with lock:
            log, _agent = await _resident(rt, session_id, permission=None, max_steps=None)
            service = SessionGoalService(log, clock=rt.clock)
            try:
                goal = service.apply(
                    GoalAction.CREATE,
                    objective=payload.objective,
                    max_rounds=payload.max_rounds,
                    acceptance=list(payload.conditions) if payload.conditions else None,
                    acceptance_source=payload.source,
                    acceptance_note=payload.note,
                    author=GoalOrigin.USER,
                    turn=log.last_turn(),
                    step=0,
                )
            except GoalStaleError as exc:
                raise HTTPException(
                    status_code=409,
                    detail={"code": str(exc.code), "message": exc.message},
                ) from exc
            except GoalError as exc:
                raise HTTPException(
                    status_code=409,
                    detail={"code": str(exc.code), "message": exc.message},
                ) from exc
            await log.flush(durable=True)
            return {"goal": goal.model_dump(mode="json") if goal is not None else None}

    @api.post("/sessions/{session_id}/goal/acceptance")
    async def amend_goal_definition(
        session_id: str, payload: AmendGoalRequest, request: Request
    ) -> dict[str, Any]:
        """用户/可信入口修改目标定义或验收条件：版本更新并作废旧核验结论，历史保留。

        必须带 `goal_id` + `revision`（CAS）。验收条件每次修改 version+1；目标原文或
        验收条件变化会使原有核验结论失效（verification 置空，等待重新核验或人工确认）。
        """
        _require_loopback_client(request)
        rt = get_runtime()
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(status_code=409, detail="session is already running a turn")
        async with lock:
            log, _agent = await _resident(rt, session_id, permission=None, max_steps=None)
            service = SessionGoalService(log, clock=rt.clock)
            try:
                goal = service.amend_definition(
                    goal_id=payload.goal_id,
                    revision=payload.revision,
                    objective=payload.objective,
                    max_rounds=payload.max_rounds,
                    acceptance=list(payload.conditions) if payload.conditions is not None else None,
                    source=payload.source,
                    note=payload.note,
                    turn=log.last_turn(),
                    step=0,
                )
            except GoalStaleError as exc:
                raise HTTPException(
                    status_code=409,
                    detail={"code": str(exc.code), "message": exc.message},
                ) from exc
            except GoalError as exc:
                raise HTTPException(
                    status_code=409,
                    detail={"code": str(exc.code), "message": exc.message},
                ) from exc
            await log.flush(durable=True)
            return {"goal": goal.model_dump(mode="json")}

    @api.post("/sessions/{session_id}/goal/confirm")
    async def confirm_goal_completion(
        session_id: str, payload: ConfirmCompletion, request: Request
    ) -> dict[str, Any]:
        """人工确认完成：显式、可审计的授权路径（写进目标快照，operation=verify）。

        安全约束（FIX-R3）：

        - 只接受本机回环地址的请求（本部署无身份鉴权：回环限制不等于身份鉴权，
          本地可访问该端口的程序仍能调用；模型没有可访问该接口的普通工具）；
        - 严格校验 session、`goal_id` 与 `revision`，不匹配返回 409 且不修改任何状态；
        - 仅允许确认"已完成但尚未通过核验"（未验证）的目标；已核验目标重复确认返回
          409 状态冲突，不增加 revision；
        - 审计记录包含目标 ID、被确认版本、确认来源（manual）、时间与备注；
        - 人工确认不是模型工具：`update_goal` 无法写入 verified / manual 来源。
        """
        _require_loopback_client(request)
        rt = get_runtime()
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(status_code=409, detail="session is already running a turn")
        async with lock:
            log, _agent = await _resident(rt, session_id, permission=None, max_steps=None)
            current = fold_goal(log.events)
            if current is None or current.phase is not GoalPhase.COMPLETE:
                raise HTTPException(
                    status_code=400, detail="session has no completed goal to confirm"
                )
            if current.id != payload.goal_id:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "GOAL_ID_MISMATCH",
                        "message": "请求确认的目标 ID 与会话当前目标不一致",
                        "current_goal_id": current.id,
                        "current_revision": current.revision,
                    },
                )
            if current.revision != payload.revision:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "GOAL_REVISION_MISMATCH",
                        "message": "请求确认的修订版本已过期，状态未修改",
                        "current_goal_id": current.id,
                        "current_revision": current.revision,
                    },
                )
            existing = current.verification
            if existing is not None and existing.state is VerificationState.VERIFIED:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "GOAL_ALREADY_VERIFIED",
                        "message": "目标已经通过核验，重复确认不会修改状态",
                        "current_goal_id": current.id,
                        "current_revision": current.revision,
                    },
                )
            if existing is not None and existing.state not in (
                VerificationState.DECLARED,
                VerificationState.UNVERIFIED,
            ):
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "GOAL_STATE_CONFLICT",
                        "message": "只有尚未验证的已完成目标可以人工确认",
                        "current_goal_id": current.id,
                        "current_revision": current.revision,
                    },
                )
            note = (payload.note or "").strip()
            reason = "用户人工确认完成" + (f"：{note}" if note else "")
            service = SessionGoalService(log, clock=rt.clock)
            updated = service.record_verification(
                state=VerificationState.VERIFIED,
                reason=reason,
                evidence=("manual_confirmation",),
                source=VerificationSource.MANUAL,
                confirmed_goal_id=current.id,
                confirmed_revision=payload.revision,
            )
            await log.flush(durable=True)
            verification = updated.verification if updated is not None else None
            audit = {
                "goal_id": current.id,
                "confirmed_revision": payload.revision,
                "result_revision": updated.revision if updated is not None else current.revision,
                "confirmation_source": VerificationSource.MANUAL.value,
                "confirmed_at": verification.checked_at if verification is not None else "",
                "note": note,
            }
            return {
                "goal": updated.model_dump(mode="json") if updated is not None else None,
                "confirmed": True,
                "audit": audit,
            }

    async def _resident(
        rt: Runtime,
        session_id: str,
        *,
        permission: PermissionMode | None = None,
        max_steps: int | None = None,
        bus: TypedEventBus | None = None,
        rebind: bool = True,
        background: bool = False,
    ) -> tuple[SessionLog, Agent]:
        """取（必要时建）这个会话的常驻 Agent，连同它持有的 log。

        **log 必须一起缓存**：`_open` 每次都 `SessionLog.load` 重新读一遍。常驻 Agent
        若继续用旧 log，两个对象会各自从"自己看到的最后一条 seq"继续追加，事件流出现
        重复 seq，整个会话再也读不出来。所以这里保证只有一个写入者。

        代价是单进程假设：CLI 或另一个 App 实例往同一个会话写事件时，常驻的这份看不到。
        这与"一个 session 同时只能跑一个 turn"是同一条约束，不是新引入的。

        `rebind=False` 用于**不启动 turn** 的投递（`/inject`）：正在跑的 Agent 不许换参数。

        **日志修复挂在这里，且只在新建分支**：新建意味着本进程此刻没有这个会话的
        写入者，也只有这时才能安全地追加修复事件。缓存命中（含正在跑的那一轮）
        一律不碰日志——修复正在执行的 Turn，等于替它还活着的写入者编一个结局。
        """
        cached = state.residents.get(session_id)
        if (
            cached is not None
            and session_id in state.stale
            and cached[1].status is AgentStatus.IDLE
        ):
            # 换过工作区：这个 Agent 的 `MemorySource` 还指着旧项目，而 `rebind_agent`
            # 只换每轮参数、不换 sources。趁它空闲换掉——正在跑的不能中途换写入者，
            # `_drop_idle_residents` 会把它留到这一步。
            state.residents.pop(session_id, None)
            state.stale.discard(session_id)
            cached = None
        if cached is not None:
            log, agent = cached
            state.residents.move_to_end(session_id)
            if rebind:
                rt.rebind_agent(
                    agent,
                    log,
                    approver=state.broker,
                    permission=permission,
                    bus=bus,
                    max_steps=max_steps,
                    background=background,
                )
            return log, agent
        # 建常驻 Agent 必须串行：两个并发请求（尤其 `/inject` 不持 turn 锁）会各自
        # 从旧 seq 造一份 log，于是事件流出现重复 seq，整个会话再也读不出来。
        async with state.create_lock(session_id):
            # 等到锁之后再查一次：前一个请求可能刚刚建好。
            again = state.residents.get(session_id)
            if again is not None:
                log, agent = again
                state.residents.move_to_end(session_id)
                if rebind:
                    rt.rebind_agent(
                        agent,
                        log,
                        approver=state.broker,
                        permission=permission,
                        bus=bus,
                        max_steps=max_steps,
                        background=background,
                    )
                return log, agent
            # 走到这里才叫"确认没有活动写入者"：本进程此刻既不持有这个会话的 Agent，
            # 也没有正在建的（创建被 create-lock 串起来）。只有此刻才允许修日志——
            # 修复是**追加事件**，在有活动写入者时做，等于给事件流塞重复 seq。
            log = await _open(rt, session_id, recover=True)
            agent = rt.agent(
                log,
                approver=state.broker,
                permission=permission,
                bus=bus,
                max_steps=max_steps,
                background=background,
            )
            state.residents[session_id] = (log, agent)
            # `protect=session_id`：刚建好的这一份不能被自己撑出来的容量挤掉。
            # 上限被占满且其余全都在跑时，它是唯一的 IDLE——不保护就会当场把
            # 自己 pop 掉，调用方拿着一个不在册的 Agent 启动 turn，下一个请求再建
            # 一份并走 repair，于是同一个会话出现两个写入者。
            _evict_residents(protect=session_id)
            return log, agent

    def _evict_residents(*, protect: str | None = None) -> None:
        """常驻 Agent 各持一份事件流，会占内存。超上限时淘汰最久没用的**空闲**会话。

        正在跑 turn 的不淘汰：淘汰它等于把一个写了一半的会话扔掉。全部都在跑就
        暂时超限——宁可多占一点内存，也不要在半途换掉写入者。

        `protect` 是刚刚建好、正要交给调用方的那一份：它此刻必然是 IDLE（turn 还没
        开始），若允许被淘汰，调用方就会拿着一个不在册的写入者去跑 turn。
        """
        while len(state.residents) > _MAX_RESIDENTS:
            victim = next(
                (
                    sid
                    for sid, (_, agent) in state.residents.items()
                    if sid != protect and agent.status is AgentStatus.IDLE
                ),
                None,
            )
            if victim is None:
                return
            state.residents.pop(victim, None)

    def _drop_idle_residents() -> None:
        """丢掉**空闲**的常驻 Agent，让下一次请求按新装配重建。

        与 `_evict_residents` 的区别是原因不是动作：那个按容量淘汰，这个按"装配变了"
        （换工作区）。两者都只碰空闲会话——正在跑的会话不能中途换写入者，见 `_resident`，
        所以它们只在 `stale` 里记一笔，由 `_resident` 在它空闲后的下一次请求里换掉。
        """
        for session_id, (_, agent) in list(state.residents.items()):
            if agent.status is AgentStatus.IDLE:
                state.residents.pop(session_id, None)
                state.stale.discard(session_id)
            else:
                state.stale.add(session_id)

    class _ApiTaskHost:
        """把后台驱动接到服务进程的**同一条串行通道**上。

        关键不是复用 Agent 对象，而是复用同一把每会话锁与同一份常驻 `(log, agent)`：
        驱动轮次和用户消息不能各拿一份 Chat 历史各写各的（重复 seq）。
        审批人沿用 `state.broker`（界面弹窗），权限沿用 `Settings.permission`
        （不提升、不自动放行），并且以 `background=True` 走无人值守执行守卫：
        OS 级沙盒接入前，后台轮次即使 ALLOW 也不自动执行宿主机命令/破坏性操作。
        `runners` 登记后 `/cancel` 对后台轮次同样生效。
        """

        def __init__(self, app_state: AppState) -> None:
            self._state = app_state

        async def with_session(self, session_id: str, body: RoundBody) -> bool:
            app_state = self._state
            rt = app_state.runtime
            if rt is None:
                return False
            lock = app_state.lock(session_id)
            if lock.locked():
                return False
            async with lock:
                bus = TypedEventBus()
                log, agent = await _resident(
                    rt, session_id, permission=None, max_steps=None, bus=bus, background=True
                )
                app_state.runners[session_id] = agent
                try:
                    await body(log, agent, bus)
                finally:
                    if app_state.runners.get(session_id) is agent:
                        app_state.runners.pop(session_id, None)
            return True

        def cancel_active(
            self,
            session_id: str,
            *,
            cause: CancelCause = CancelCause.DISPOSED,
            reason: str | None = None,
        ) -> bool:
            agent = self._state.runners.get(session_id)
            if agent is None:
                return False
            agent.cancel(cause, reason=reason)
            return True

    @api.post("/sessions/{session_id}/messages")
    async def send_message(session_id: str, payload: SendMessage) -> dict[str, Any]:
        rt = get_runtime()
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(status_code=409, detail="session is already running a turn")
        async with lock:
            log, agent = await _resident(
                rt, session_id, permission=payload.permission, max_steps=payload.max_steps
            )
            command = commands.parse(payload.text)
            if command is not None:
                # 非流式端点也认命令：脚本与 CLI 用它，不该只有界面能用。
                return await _run_command(log, command)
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
    async def stream(
        session_id: str,
        payload: SendMessage,
        request: Request,
        after_seq: int = Query(default=-1, ge=-1),
    ) -> StreamingResponse:
        rt = get_runtime()
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(status_code=409, detail="session is already running a turn")

        bus = TypedEventBus()

        async def run_turn() -> Any:
            async with lock:
                # 必须在锁内取常驻 Agent。若在锁外取，两个并发请求会各自拿到同一份旧快照；
                # 前一个 turn 写完后，后一个仍从旧 seq 继续追加，事件流出现重复 seq，
                # 整个会话再也无法读取。
                log, agent = await _resident(
                    rt,
                    session_id,
                    permission=payload.permission,
                    max_steps=payload.max_steps,
                    bus=bus,
                )
                command = commands.parse(payload.text)
                if command is not None:
                    # 命令不经过模型：省一次调用，而且结果可预测——`/goal clear`
                    # 让模型解释"好的我清掉了"只是多一层可能出错的转述。
                    await _run_command(log, command, bus=bus)
                    return "command"
                state.runners[session_id] = agent
                try:
                    agent.send(payload.text)
                    return await agent.run_turn()
                finally:
                    state.runners.pop(session_id, None)

        async def generator() -> AsyncIterator[bytes]:
            queue: asyncio.Queue[str] = asyncio.Queue()
            # 落盘控制事件（goal/change、todo/update、approval/*、task/* 等）不走 Runtime
            # 广播总线，只能在流内按 seq 增量补帧（白名单 + 脱敏）。
            cursor = after_seq

            def flush_control_frames() -> list[bytes]:
                nonlocal cursor
                cached = state.residents.get(session_id)
                if cached is None:
                    return []
                events = cached[0].events
                frames: list[bytes] = []
                for event in list(events):
                    if event.seq <= cursor:
                        continue
                    name = str(event.type)
                    if name not in _SESSION_EVENT_FRAMES:
                        cursor = event.seq
                        continue
                    frame = json.dumps(
                        {
                            "type": name,
                            "data": sanitize_event_data(name, event.data),
                        },
                        ensure_ascii=False,
                        default=str,
                    )
                    frames.append(f"data: {frame}\n\n".encode())
                    cursor = event.seq
                return frames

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
                    for control_frame in flush_control_frames():
                        yield control_frame
                    try:
                        chunk = await asyncio.wait_for(queue.get(), timeout=0.2)
                    except TimeoutError:
                        # 先看"还有没有东西要发"，再看"对面还在不在"。
                        # 顺序反过来的话，一个**很快**的请求（斜杠命令、命中缓存的回答）
                        # 会在第一条帧入队之前就被断开检查判死：任务取消、队列作废、
                        # 用户看到一个 200 的空响应，而他明明发了话。
                        for control_frame in flush_control_frames():
                            yield control_frame
                        if queue.empty() and task.done():
                            break
                        if queue.empty() and await request.is_disconnected():
                            task.cancel()
                            break
                        yield b": keepalive\n\n"
                        continue
                    yield chunk.encode("utf-8")
                # 收尾：把本轮末尾刚写入的控制事件补完（例如 turn-end 前的 goal/change）。
                for control_frame in flush_control_frames():
                    yield control_frame
                with contextlib.suppress(BaseException):
                    await task
                # 任务抛异常时以前是静默的：帧队列空、状态码 200、用户看到一条空回复，
                # 而屏幕上连"失败了"都不会出现。宁可多一条提示帧，也不要让人对着空白猜。
                if not task.cancelled() and (exc := task.exception()) is not None:
                    frame = json.dumps(
                        {
                            "type": "agent/notice",
                            "data": {"text": f"这一轮没跑起来：{exc}", "source": "error"},
                        },
                        ensure_ascii=False,
                        default=str,
                    )
                    yield f"data: {frame}\n\n".encode()
            finally:
                for unsubscribe in unsubscribers:
                    unsubscribe()
                if not task.done():
                    task.cancel()

        return StreamingResponse(generator(), media_type="text/event-stream")

    @api.get("/sessions/{session_id}/status")
    async def session_status(session_id: str) -> dict[str, Any]:
        """这个会话现在在忙吗，以及 inbox 里还压着几条。

        没有它，外部（手机、语音、另一个会话）只能靠**撞一次 409** 才知道"它在跑"——
        那不是查询，是探测。`resident: false` 表示这个会话还没有常驻 Agent（从没跑过 turn），
        此时它必然空闲，但 inbox 也是空的。
        """
        cached = state.residents.get(session_id)
        if cached is None:
            return {
                "resident": False,
                "status": str(AgentStatus.IDLE),
                "pending_next_turn": 0,
                "pending_next_step": 0,
            }
        _, agent = cached
        return {
            "resident": True,
            "status": str(agent.status),
            "pending_next_turn": agent.inbox.pending(InboxKind.NEXT_TURN),
            "pending_next_step": agent.inbox.pending(InboxKind.NEXT_STEP),
        }

    @api.post("/sessions/{session_id}/steer")
    async def steer(session_id: str, payload: InboxText) -> dict[str, Any]:
        """运行中插话：下一个 step 边界进上下文（人可以在工具执行间隙补充一句）。

        空闲时返回 409 而不是替它启动一个 turn——"插话"不该凭空花一次模型调用。
        想在空闲时说话，用 `/messages`。
        """
        cached = state.residents.get(session_id)
        if cached is None or cached[1].status is not AgentStatus.RUNNING:
            raise HTTPException(
                status_code=409, detail="session is not running a turn; use /messages"
            )
        agent = cached[1]
        item = agent.steer(payload.text)
        return {
            "id": item.id,
            "kind": str(item.kind),
            "pending_next_step": agent.inbox.pending(InboxKind.NEXT_STEP),
        }

    @api.post("/sessions/{session_id}/inject")
    async def inject(session_id: str, payload: InboxText) -> dict[str, Any]:
        """入队但**不唤醒**：空闲时它躺在 inbox 里，等下一次 turn 启动后在 step 边界消费。

        这是"顺便告诉你一件事"与"我现在就要你处理"的区别。没有它，任何通知都会把
        空闲的 agent 叫起来干活——用户会为一句闲聊付一次模型调用的钱。
        """
        rt = get_runtime()
        # `rebind=False`：投递不启动 turn，也就不该换掉正在跑的那一轮的参数。
        _, agent = await _resident(rt, session_id, rebind=False)
        item = agent.inject(payload.text)
        return {
            "id": item.id,
            "kind": str(item.kind),
            "pending_next_step": agent.inbox.pending(InboxKind.NEXT_STEP),
        }

    @api.get("/sessions/{session_id}/approvals")
    async def pending_approvals(session_id: str) -> list[dict[str, Any]]:
        """待审批列表：完整产品元信息（approval_id/session_id/tool_call_id/tool/arguments 脱敏/
        danger/reason/must_confirm/rememberable/requested_at/timeout_at）。"""
        return state.broker.pending_payloads(session_id)

    @api.post("/sessions/{session_id}/approvals/{call_id}")
    async def decide(session_id: str, call_id: str, payload: ApprovalDecision) -> JSONResponse:
        if not state.broker.resolve_for_session(session_id, call_id, payload):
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
        # 常驻 Agent 持有这个会话的 log。删了会话却留着它，下一次投递会往一个
        # 已经被移进 _trash 的路径里写，得到"删了但又冒出来"的幽灵会话。
        state.residents.pop(session_id, None)
        # 过期标记一起清掉：留着它只会让这个 set 随"切工作区期间删掉的会话"无限长。
        state.stale.discard(session_id)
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

    @api.get("/skills/errors")
    async def skill_errors() -> list[dict[str, str]]:
        """没能加载的 SKILL.md。

        坏技能不再让启动失败（见 `extensions/skill.py`），但必须让它**看得见**：
        否则用户看到的现象是"技能放进去了却没生效"，而原因既不在日志也不在界面。
        """
        return [
            {"path": str(error.path), "message": error.message}
            for error in get_runtime().skills.errors
        ]

    @api.get("/workspaces")
    async def workspaces() -> dict[str, Any]:
        """工作区候选。当前项排在首位，前端下拉直接渲染。"""
        rt = get_runtime()
        options = rt.workspace_options()
        return {"current": rt.settings.workspace.resolve().as_posix(), "options": options}

    @api.post("/workspace/switch")
    async def workspace_switch(payload: WorkspaceSwitchRequest) -> dict[str, Any]:
        """切换工作区。只允许白名单里的路径，越界返回 400 而不是静默失败。"""
        rt = get_runtime()
        try:
            result = rt.switch_workspace(payload.path)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # 常驻 Agent 的 `sources` 里握着**旧** workspace 的 `MemorySource`（它只在
        # `rt.agent()` 里现造，`rebind_agent` 不换 sources）。不清掉，切过去之后它还会
        # 把上一个项目的记忆注入这一轮的 system——串用换了个地方发生而已。
        _drop_idle_residents()
        return result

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
                raise HTTPException(status_code=422, detail="brightness 必须是 0-100 的整数")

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
            raise HTTPException(
                status_code=code, detail=f"{exc.status.value}: {exc.message}"
            ) from exc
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
                    frame = json.dumps({"type": "snapshot", "data": data}, ensure_ascii=False)
                    yield f"data: {frame}\n\n".encode()
                else:
                    yield b": keepalive\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(generator(), media_type="text/event-stream")

    # —— FE-04 产品接口层：任务管理 / 记忆与经历 / 运行能力（路由模块复用同一 AppState） ——

    async def _resident_adapter(
        rt: Runtime, session_id: str, **kwargs: Any
    ) -> tuple[SessionLog, Agent]:
        return await _resident(rt, session_id, **kwargs)

    deps = ApiDeps(
        state=state,
        get_runtime=get_runtime,
        resident=_resident_adapter,
        open_session=_open,
    )
    register_task_routes(api, deps)
    register_memory_routes(api, deps)
    register_ops_routes(api, deps)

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
        if (
            full_path
            and candidate.is_file()
            and candidate.resolve().is_relative_to(ui_dir.resolve())
        ):
            return FileResponse(candidate)
        return FileResponse(index)


def _resolve_in_workspace(workspace: Workspace, path: str) -> Path:
    try:
        return workspace.resolve(path)
    except (ExecError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


_LOOPBACK_HOSTS = frozenset({"localhost"})


def _is_loopback_host(host: str) -> bool:
    if host in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _require_loopback_client(request: Request) -> None:
    """可信目标/确认接口只接受本机回环请求。

    明确边界：这只是降低"服务意外暴露到外部网络"的风险，**不等于身份鉴权**——
    本机上的任何程序/用户只要能访问该端口，仍可调用这些接口。
    """
    client = request.client
    host = client.host if client is not None else ""
    if not _is_loopback_host(host):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "LOCAL_LOOPBACK_ONLY",
                "message": (
                    "该接口只接受来自本机回环地址的请求；本部署没有身份鉴权，不能直接开放到外部网络"
                ),
            },
        )


def _session_workspace(log: Any, runtime: Runtime) -> Path | None:
    meta = getattr(log, "meta", None)
    cwd = getattr(meta, "cwd", None)
    if cwd:
        return Path(cwd)
    workspace = getattr(getattr(runtime, "settings", None), "workspace", None)
    return Path(workspace) if workspace else None


async def _open(runtime: Runtime, session_id: str, *, recover: bool = False) -> Any:
    """打开会话。`recover=True` 表示调用方**即将独占写入**，允许顺手修半开现场。

    默认 `False` 是刻意的：这个函数被 `GET /sessions/{id}`、改名、用量统计之类的
    只读路径共用。让"看一眼"默认带上写副作用，是最容易被后来者踩中的一类坑。
    """
    try:
        if recover:
            return await runtime.resume_session(session_id)
        return await runtime.open_session(session_id)
    except (FileNotFoundError, SessionError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


async def _run_command(log: Any, command: commands.Command, *, bus: Any = None) -> dict[str, Any]:
    """执行一条斜杠命令：落盘 → （可选）广播 → 返回给调用方的结果。

    用户的输入仍然作为 `user_message` 落盘（他确实打了这句话），
    而命令的**输出**不落盘、只广播：它不是模型说的话，进对话历史会污染上下文，
    也会让下一轮的多模态消息里出现一条"凭空出现的助手发言"。

    `turn` 用"最后一条 turn"而不是新开一个：命令不属于任何 turn，硬造一个
    会让日志里出现有 `turn/end` 却没有 `turn/start` 的残轮。
    """
    current = fold_goal(log.events)
    result = commands.run(command, current)
    log.user_message(command.text)
    if result.operation is not None:
        log.goal_change(current, operation=result.operation, turn=log.last_turn(), step=0)
    await log.flush(durable=True)
    if bus is not None:
        await bus.emit(EVENT_NOTICE, NoticeRaised(text=result.text, source="command"))
    return {
        "command": command.text,
        "text": result.text,
        "operation": result.operation,
        "goal": result.goal.model_dump(mode="json") if result.goal is not None else None,
    }


__all__ = ["ApprovalBroker", "create_app"]
