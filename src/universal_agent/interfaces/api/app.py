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
import hashlib
import hmac
import importlib
import inspect
import logging
import os
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from pydantic import BaseModel, ValidationError

from universal_agent.agent.inbox import InboxKind
from universal_agent.agent.loop import (
    Agent,
    AgentStatus,
)
from universal_agent.agent.loop_support import TurnResult
from universal_agent.agent.runtime_events import (
    EVENT_ASSISTANT,
    EVENT_CHUNK,
    EVENT_COMPACTED,
    EVENT_DRIFT,
    EVENT_LLM_TRACE,
    EVENT_NOTICE,
    EVENT_STEP_START,
    EVENT_TOOL_FINISH,
    EVENT_TOOL_START,
    EVENT_TURN_END,
    EVENT_TURN_START,
)
from universal_agent.agenthub import adapters as agent_adapters
from universal_agent.agenthub import group as agent_group
from universal_agent.agenthub.appserver import close_codex_pool, get_codex_pool
from universal_agent.agenthub.group import GroupError
from universal_agent.agenthub.runner import ExternalRunHandle, run_external_turn
from universal_agent.agenthub.store import AgentHubStore
from universal_agent.bootstrap.application import Runtime, WorkspaceBindingError
from universal_agent.bootstrap.lifecycle import (
    LifecycleState,
    ServicePhase,
)
from universal_agent.bootstrap.persistent import (
    PersistentTaskDriver,
    _proactive_claim_gate,
)
from universal_agent.bootstrap.worktree_git import (
    GitWorktreeError,
    apply_worktree_includes,
    create_git_worktree,
    git_base_drift,
    git_head_commit,
    git_merge_conflicts,
    git_root,
    git_stage_all,
    git_staged_diff,
    git_worktree_changes,
    remove_git_worktree,
)
from universal_agent.config.settings import (
    Settings,
    refresh_model_budget,
    update_env_file,
)
from universal_agent.heartbeat.contracts import (
    HeartbeatCheckRequest,
    HeartbeatRunResult,
)
from universal_agent.interfaces.api.auth import (
    ObjectAccess,
    issue_device,
    register_identity,
    require_session,
    session_visible,
)
from universal_agent.interfaces.api.common import (
    admin_token_matches,
    is_loopback_host,
    presented_admin_token,
    require_admin_token,
    sse_frame,
)

# FE 产品接口层（补齐新后端尚未覆盖的产品 API）
from universal_agent.interfaces.api.product_support import (
    EVENT_APPROVAL_DECIDED,
    EVENT_APPROVAL_REQUESTED,
    NOTICE_STREAM_EVENTS,
    ApiDeps,
    NoticeHistory,
    emit_product_event,
    error_status,
)
from universal_agent.interfaces.api.product_views import (
    recovery_view,
    sanitize_event_data,
    settings_diagnostic_view,
    settings_with_budget,
    task_projection,
)
from universal_agent.interfaces.api.requests import (
    AmendGoalRequest,
    ApprovalDecision,
    ChangeForceRequest,
    ConfirmCompletion,
    CreateGoalRequest,
    DenyRuleRequest,
    ExternalToolsToggle,
    GrantCreate,
    GrantUpdate,
    GroupDispatchRequest,
    GroupParticipantInput,
    GroupPauseRequest,
    GroupTaskClaimRequest,
    GroupTaskCleanupRequest,
    GroupTaskDecisionRequest,
    GroupTaskSubmitRequest,
    HomeAction,
    InboxText,
    ModelPreferences,
    ModelProfileCreate,
    ModelProfilePatch,
    NewSession,
    OrchestrationGateResolveRequest,
    OrchestrationMessageAckRequest,
    OrchestrationMessageSendRequest,
    OrchestrationQuestionAnswerRequest,
    OrchestrationReportRequest,
    OrchestrationTaskCreateRequest,
    OrchestrationTaskDispatchRequest,
    OrchestrationTaskGateRequest,
    OrchestrationWorkerAckRequest,
    OrchestrationWorkerAskRequest,
    OrchestrationWorkerMessageRequest,
    PluginClaimRequest,
    QuestionAnswerRequest,
    RenameSession,
    SendMessage,
    SessionAgentPatch,
    SessionModelPatch,
    SessionWorkspacePatch,
    SettingsPatch,
    SkillInstallRequest,
    WorkspaceCreateRequest,
    WorkspaceDeleteRequest,
    WorkspaceHideRequest,
    WorkspacePickRequest,
    WorkspaceRestoreRequest,
    WorkspaceSwitchRequest,
    WorldToggle,
)
from universal_agent.interfaces.api.routes_agents import register_agent_routes
from universal_agent.interfaces.api.routes_attachments import prepare_attachments
from universal_agent.interfaces.api.routes_env import register_env_routes
from universal_agent.interfaces.api.routes_files import register_file_routes
from universal_agent.interfaces.api.routes_heartbeat import register_heartbeat_routes
from universal_agent.interfaces.api.routes_llm_trace import register_llm_trace_routes
from universal_agent.interfaces.api.routes_memory import register_memory_routes
from universal_agent.interfaces.api.routes_ops import register_ops_routes
from universal_agent.interfaces.api.routes_pet import register_pet_routes
from universal_agent.interfaces.api.routes_tasks import register_task_routes
from universal_agent.interfaces.api.routes_terminal import register_terminal_routes
from universal_agent.interfaces.api.routes_unified_tasks import register_unified_task_routes
from universal_agent.interfaces.api.support import (
    _mount_ui,
    _open,
    _require_loopback_client,
    _require_trusted_origin,
    _run_command,
    _session_workspace,
    _tool_state_view,
    _workspace_occupants,
    resource_root_allowed,
    resume_dispatch_state,
    resume_execution_evidence,
)
from universal_agent.interfaces.voice.routes import register_voice_routes
from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.cancel import CancelCause
from universal_agent.kernel.errors import (
    ConfigError,
    ErrorCode,
    SessionError,
)
from universal_agent.kernel.goal import (
    GoalAction,
    GoalError,
    GoalOrigin,
    GoalPhase,
    GoalStaleError,
    VerificationSource,
    VerificationState,
)
from universal_agent.kernel.ids import SessionId
from universal_agent.model.catalog import ModelCatalog, ModelProfile, new_model_id
from universal_agent.model.registry import LlmRegistry
from universal_agent.model.types import AssistantMessage, TextBlock
from universal_agent.notification.adapters import emit_security_notice
from universal_agent.notification.routes import register_notification_routes
from universal_agent.observability.metrics import SessionMetrics
from universal_agent.orchestration import (
    ADDRESS_ALL,
    DEFAULT_DEAD_GRACE_SECONDS,
    DEFAULT_DISPATCH_TIMEOUT,
    DEFAULT_STALL_SECONDS,
    LIVENESS_TIMEOUT,
    WORKER_OUTCOMES,
    OrchestrationError,
    WorkerQuestion,
    WorkerReport,
    is_coordinator_address,
    message_reaches,
    parse_message_address,
    retry_delay_from_env,
    split_worker_question,
    split_worker_report,
)
from universal_agent.orchestration.store import OrchestrationStore
from universal_agent.scheduler.contracts import TriggerRecord
from universal_agent.security.contracts import (
    ApprovalRecord,
    GrantStatus,
    ResumeStatus,
)
from universal_agent.security.permission import (
    ApprovalRequest,
    DangerLevel,
    PermissionMode,
)
from universal_agent.security.service import AuthorizationService, BindingUnavailable
from universal_agent.session import commands
from universal_agent.session.events import (
    SessionEventType,
    TurnEndReason,
)
from universal_agent.session.evidence import evidence_of_turn
from universal_agent.session.goal import (
    SessionGoalService,
    fold_goal,
)
from universal_agent.session.log import Participant, SessionLog
from universal_agent.session.projection import (
    goal_of,
    latest_todos,
)
from universal_agent.skill.skill import SkillError
from universal_agent.task.driver import (
    DRIVER_INBOX_SOURCE,
    assess_task,
)
from universal_agent.task.rounds import (
    RoundBody,
    dispatch_unified_turn,
    task_workspace_matches,
)
from universal_agent.task.service import TaskManagementError
from universal_agent.task.verification import shell_sandbox_of
from universal_agent.tool.definitions.media import MAX_VIDEO_FRAMES
from universal_agent.tool.execution.changes import (
    APPLIED,
    FAILED,
    WORKSPACE_OWNERSHIP_MISMATCH,
    WORKSPACE_OWNERSHIP_UNKNOWN,
    ChangeError,
    ChangeJournal,
    ChangeRecord,
    apply_pending,
    revert_record,
    revert_session_changes,
)
from universal_agent.tool.types import ActionStatus
from universal_agent.voice.service import VoiceService
from universal_agent.world.home.model import (
    EntityType,
    HomeError,
    HomeSnapshot,
)

_LOGGER = logging.getLogger(__name__)

# `/stream` 中从落盘会话事件转发的白名单（前端产品接口层使用）。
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
        "group/paused",
        "group/dispatch",
        "group/turn",
        "group/task",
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
    EVENT_LLM_TRACE,
    EVENT_TURN_END,
)


def _bus_forwarder(
    queue: asyncio.Queue[tuple[str, Any]], event_name: str
) -> Callable[[Any], Awaitable[None]]:
    """总线事件带事件名入队，出队时才按当前授权生成 SSE 帧。

    帧里必须带事件名：这些 payload 之间没有共同判别字段，前端只能靠事件名识别形状。
    """

    async def forward(payload_: Any) -> None:
        data = payload_.model_dump(mode="json") if isinstance(payload_, BaseModel) else payload_
        await queue.put((event_name, data))

    return forward


async def sse_queue_stream(
    request: Request,
    queue: asyncio.Queue[tuple[str, Any]],
    *,
    timeout_s: float,
    on_tick: Callable[[], tuple[list[bytes], bool]] | None = None,
    visible: Callable[[Request, str, Any], bool] | None = None,
) -> AsyncIterator[bytes]:
    """薄 SSE 队列消费器：等待队列帧，超时发 keepalive，客户端断开即结束。

    `on_tick` 供 `/stream` 冲刷控制帧：每轮等待前、超时后及收尾各调用一次，返回
    `(待发控制帧, 是否结束)`；结束标志只在超时分支生效，以保持控制帧 flush 顺序。
    """

    def tick() -> tuple[list[bytes], bool]:
        return on_tick() if on_tick is not None else ([], False)

    while True:
        frames, _ = tick()
        for frame in frames:
            yield frame
        try:
            event, payload = await asyncio.wait_for(queue.get(), timeout=timeout_s)
        except TimeoutError:
            frames, stop = tick()
            for frame in frames:
                yield frame
            if stop or (queue.empty() and await request.is_disconnected()):
                break
            yield b": keepalive\n\n"
            continue
        if visible is None or visible(request, event, payload):
            yield sse_frame(event, payload).encode("utf-8")
    frames, _ = tick()
    for frame in frames:
        yield frame


# 常驻 Agent 的个数上限。每个都持有一份事件流与一个工具注册表；超过就淘汰最久没用的
# 空闲会话（正在跑 turn 的不淘汰，见 `_evict_residents`）。
_MAX_RESIDENTS = 32

# 实体 id 必须形如 `light.living_room_main`：与 MqttHomeStore.topic_for 的要求一致，
# 校验挡在路由层，坏输入到不了世界层。
_ENTITY_ID_RE = re.compile(r"^[a-z]+\.[a-z0-9_]+$")

# P1-B 结构化提问的旁路通知事件（与 `bootstrap/question_wiring.py` 常量同值；interfaces
# 层不 import bootstrap，常量在此就近声明，仅用于进程内通知历史/SSE 可观测）。
EVENT_QUESTION_ASKED = "question/asked"
EVENT_QUESTION_ANSWERED = "question/answered"

# 编排监督器默认值：全局在途派发上限与轮询间隔（环境变量可覆盖）。
DEFAULT_ORCH_CONCURRENCY = 3
DEFAULT_ORCH_SUPERVISOR_INTERVAL = 1.0


def _orch_concurrency() -> int:
    raw = os.environ.get("UA_ORCH_CONCURRENCY", "").strip()
    try:
        value = int(raw) if raw else DEFAULT_ORCH_CONCURRENCY
    except ValueError:
        value = DEFAULT_ORCH_CONCURRENCY
    return max(1, value)


def _orch_supervisor_interval() -> float:
    raw = os.environ.get("UA_ORCH_SUPERVISOR_INTERVAL", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_ORCH_SUPERVISOR_INTERVAL
    except ValueError:
        value = DEFAULT_ORCH_SUPERVISOR_INTERVAL
    return max(0.05, value)


def _orch_retry_delay() -> float:
    return retry_delay_from_env()


def _orch_env_seconds(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = default
    return max(0.0, value)


def _orch_dispatch_timeout() -> float:
    """单次派发硬超时秒数（`UA_ORCH_DISPATCH_TIMEOUT`，默认 3600）。"""
    return _orch_env_seconds("UA_ORCH_DISPATCH_TIMEOUT", DEFAULT_DISPATCH_TIMEOUT)


def _orch_stall_seconds() -> float:
    """无心跳判定阈值秒数（`UA_ORCH_STALL_SECONDS`，默认 900）。"""
    return _orch_env_seconds("UA_ORCH_STALL_SECONDS", DEFAULT_STALL_SECONDS)


def _orch_dead_grace() -> float:
    """失联判定宽限秒数（`UA_ORCH_DEAD_GRACE`，默认 60）：留出派发登记执行器的窗口。"""
    return _orch_env_seconds("UA_ORCH_DEAD_GRACE", DEFAULT_DEAD_GRACE_SECONDS)


DEFAULT_GROUP_BASE_DRIFT_LIMIT = 20


def _group_base_drift_limit() -> int:
    """写任务基线允许落后主仓的提交数阈值（`UA_GROUP_BASE_DRIFT_LIMIT`，默认 20）。"""
    raw = os.environ.get("UA_GROUP_BASE_DRIFT_LIMIT", "").strip()
    try:
        value = int(raw) if raw else DEFAULT_GROUP_BASE_DRIFT_LIMIT
    except ValueError:
        value = DEFAULT_GROUP_BASE_DRIFT_LIMIT
    return max(0, value)


# 心跳节流：事件密集时最多每秒写一次库（心跳只用于看护判断，不需要逐事件落盘）。
_ORCH_HEARTBEAT_MIN_INTERVAL = 1.0

# 任务输出回看：单个派发的原始输出最大返回字符数（超出截断并标记 output_truncated）。
_ORCH_OUTPUT_TEXT_LIMIT = 20_000


def _orchestration_usage(result: Any) -> dict[str, int] | None:
    """从回合结果里取 token 用量（无用量/为 0 返回 None），供编排统计展示。"""
    usage = getattr(result, "usage", None)
    if usage is None:
        return None
    total_fn = getattr(usage, "total", None)
    try:
        total = int(total_fn()) if callable(total_fn) else 0
    except Exception:  # pragma: no cover - 第三方 usage 形状异常时不影响结算
        return None
    if total <= 0:
        return None
    return {
        "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
        "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
        "total_tokens": total,
    }


def _scheduled_turn_confirmed(log: SessionLog, baseline: int, turn: int) -> bool:
    """按日志的统一执行证据配对；漏记、重复回指、同轮重号均不能报成功。"""
    events = log.events
    evidence = evidence_of_turn(events, turn)
    if (
        evidence.end_reason is not TurnEndReason.COMPLETED
        or evidence.trigger != "external"
        or evidence.task_id is not None
        or len(evidence.tool_calls) != len(evidence.tool_results)
    ):
        return False
    # 统一查询只返回可归属的事件，窗口中还存在任何无法归属的调用或结果也要拒绝。
    observed = [e for e in events if e.seq >= baseline]
    starts = [e.data.get("turn") for e in observed if e.type is SessionEventType.TURN_START]
    if starts != [turn]:
        return False
    for kind, verified in (
        (SessionEventType.TOOL_CALL, evidence.tool_calls),
        (SessionEventType.TOOL_RESULT, evidence.tool_results),
    ):
        if tuple(e for e in observed if e.type is kind) != verified:
            return False
    return all(
        isinstance(message := e.data.get("message"), dict) and message.get("is_error") is False
        for e in evidence.tool_results
    )


# 创建互斥锁表的有界上限。`create_locks` 按 session_id 累积、会话删除后也未必清空；
# 设上限防止长跑进程无限增长。超限时只回收最早的"无人持有且无人等待"的锁——
# 正在使用/排队的锁绝不回收，否则同会话会同时存在两把锁，破坏常驻 Agent 的
# 单写入者互斥。
MAX_CREATE_LOCKS = 256


class _ResourceMeter:
    """Keep only numeric samples. Shared processes must never be charged to every participant."""

    def __init__(self) -> None:
        self.usage: dict[str, dict[str, int]] = {}
        self.history: list[str] | None = None
        self.last: dict[tuple[int, float], tuple[float, float, float | None]] = {}
        self.lock = asyncio.Lock()

    def record(self, sid: str, log: Any) -> None:
        totals: dict[str, int] = {}
        for event in log.events:
            if event.type is not SessionEventType.ASSISTANT_MESSAGE:
                continue
            sender = event.data.get("sender")
            usage = event.data.get("usage")
            if isinstance(sender, str) and isinstance(usage, dict):
                sent, received = usage.get("input_tokens"), usage.get("output_tokens")
                if isinstance(sent, int) and isinstance(received, int) and min(sent, received) >= 0:
                    totals[sender] = totals.get(sender, 0) + sent + received
        self.usage[sid] = totals

    async def restore_history(self, rt: Runtime) -> None:
        """Backfill old groups in bounded batches, without taking over their logs."""
        if self.history is None:
            self.history = [
                str(meta.session_id)
                for meta in reversed(await rt.list_sessions())
                if meta.kind == "group"
            ]
        for _ in range(min(8, len(self.history))):
            sid = self.history[-1]
            if sid not in self.usage:
                try:
                    log = await rt.open_session(sid)
                except Exception:
                    _LOGGER.warning("Unable to read historical group usage for %s", sid)
                else:
                    # A live dispatch can finish while the log is being read.
                    if sid not in self.usage:
                        self.record(sid, log)
            self.history.pop()

    def sample(self, pids: list[int]) -> dict[int, dict[str, Any]]:
        # Older packaged desktops may lack the dependency. Keep token reporting available.
        try:
            ps = importlib.import_module("psutil")
        except ImportError:
            return {}
        cores = os.cpu_count() or 1
        next_samples: dict[tuple[int, float], tuple[float, float, float | None]] = {}
        result: dict[int, dict[str, Any]] = {}
        for pid in set(pids):
            try:
                proc = ps.Process(pid)
                with proc.oneshot():
                    key = (pid, proc.create_time())
                    times = proc.cpu_times()
                    rss = proc.memory_info().rss
            except (ps.Error, OSError):
                continue
            now = time.monotonic()
            cpu = times.user + times.system
            old = self.last.get(key)
            # Reuse a recent measurement across simultaneous dashboards.
            if old and old[2] is not None and now - old[0] < 0.5:
                next_samples[key] = old
                result[pid] = {"cpu_percent": old[2], "memory_bytes": rss}
                continue
            percent = None
            if old and 0 < now - old[0] <= 10:
                percent = round(
                    min(100.0, max(0.0, (cpu - old[1]) * 100 / (now - old[0]) / cores)), 2
                )
            next_samples[key] = (now, cpu, percent)
            result[pid] = {"cpu_percent": percent, "memory_bytes": rss}
        self.last = next_samples
        return result


class AppState:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.runtime: Runtime | None = None
        # 审批代理：lifespan 启动时装配为 `rt.approvals`（UnifiedApprovalBroker），
        # 此前不对外提供审批能力（与历史上"启动后即被覆写"的时序一致）。
        self.broker: Any = None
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
        # 正在跑的轮次句柄：内置 Agent 或外部智能体适配器的 ExternalRunHandle。
        # `/cancel` 只依赖 `.cancel(cause, reason=...)` 这一个约定。
        self.runners: dict[str, Any] = {}
        # 群聊派发进行中的会话：session_id → {"dispatch_id", "targets", "runners": {pid: handle}}。
        # 每个群聊同一时刻只允许一次派发（由该会话的 turn 锁串行化）。
        self.group_runs: dict[str, dict[str, Any]] = {}
        # 编排派发的活跃执行器：orch dispatch_id → 执行句柄。看护据此区分
        # "进程还活着但没心跳"（stalled）与"根本没有执行器"（lost）。
        self.orch_runners: dict[str, Any] = {}
        # 正在处理用户实时请求（/messages、/stream）的会话：心跳资源让位探针据此判断
        # 用户是否在场；后台驱动/心跳自身不计入，避免互相让位成永远不跑。
        self.interactive_sessions: set[str] = set()
        # 常驻 Agent：session_id → (log, agent)。**log 必须一起缓存**，原因见 `_resident`。
        self.residents: OrderedDict[str, tuple[SessionLog, Agent]] = OrderedDict()
        # 装配换过（目前只有换工作区）但当时**正在跑 turn** 的会话。它们的 Agent 已经
        # 不该再用，可中途换写入者会让事件流出现重复 seq，所以只能等它空闲下来。
        self.stale: set[str] = set()
        # 持续任务驱动（服务生命周期内存在）。关闭 `task_driver` 时为 None。
        self.driver: PersistentTaskDriver | None = None
        # FIX-02：管理面凭据（create_app 注入）。不写日志、不进模型上下文/工具返回。
        self.admin_token: str = ""
        # R07：一次性管理配对码 code -> 过期时刻（monotonic）。只用于桌面启动器把
        # 管理会话交给浏览器；短期、单次使用，码本身不是长期凭据，不写日志/配置响应。
        self.admin_pair_codes: dict[str, tuple[float, str | None]] = {}
        # 语音交互服务：由 `create_app` 在构造 state 后立即填入（此处只声明类型）。
        self.voice: Any = None
        # 后端入口是否开启 Windows 系统通知（桌面/API 服务默认开，测试/嵌入式默认关）。
        self.desktop_notify: bool = False
        # 等轮次结束后补写的会话注记任务（持强引用，防止 asyncio 只持弱引用被回收）。
        self.note_tasks: set[asyncio.Task[Any]] = set()
        # 多智能体编排状态（P0 任务层）：独立 SQLite（`<data_dir>/orchestration.db`），
        # 存 Run / Task / Dispatch / Message / DecisionGate；连接在首次使用时才建立。
        self.orchestration = OrchestrationStore(settings.data_dir, retry_delay=_orch_retry_delay())

    def issue_admin_pair_code(self, ttl_s: float = 60.0, *, issuer: str | None = None) -> str:
        """仅本地控制面或已配对设备可签发；签发者撤销使未使用的票据一并失效。"""
        self._prune_admin_pair_codes()
        if len(self.admin_pair_codes) >= 32:
            raise HTTPException(429, detail="待用配对码过多，请稍后重试")
        code = secrets.token_urlsafe(24)
        self.admin_pair_codes[code] = (time.monotonic() + ttl_s, issuer)
        return code

    def consume_admin_pair_code(self, code: str) -> str | None:
        self._prune_admin_pair_codes()
        record = self.admin_pair_codes.pop(code, None)
        if record is None:
            raise HTTPException(
                403,
                detail={"code": "ADMIN_PAIR_INVALID", "message": "配对码无效或已过期，请重新配对"},
            )
        return record[1]

    def _prune_admin_pair_codes(self) -> None:
        now = time.monotonic()
        for code, (expiry, _) in list(self.admin_pair_codes.items()):
            if expiry <= now:
                self.admin_pair_codes.pop(code, None)

    def lock(self, session_id: str) -> asyncio.Lock:
        # TASK-04：Runtime 在线时统一用它的会话锁字典——API turn、后台驱动、
        # 心跳三者共用同一把 per-session Lock，防止同会话并发写入/状态覆盖。
        # 无 Runtime（纯单元测试）时退回本地字典，行为与旧实现一致。
        if self.runtime is not None:
            return self.runtime.session_locks.setdefault(session_id, asyncio.Lock())
        return self.locks.setdefault(session_id, asyncio.Lock())

    def create_lock(self, session_id: str) -> asyncio.Lock:
        lock = self.create_locks.get(session_id)
        if lock is not None:
            return lock
        lock = asyncio.Lock()
        self.create_locks[session_id] = lock
        # 刚建好的这把可能还无人持有，但它是本次调用要返回的锁：必须保留，
        # 否则调用方拿到的锁不在表里，下一次同会话调用会另建一把，破坏互斥。
        self._trim_create_locks(keep=session_id)
        return lock

    def release_create_lock(self, session_id: str) -> bool:
        """释放某会话的创建互斥（仅当无人持有/等待时移除）；返回是否移除。"""
        return self._drop_idle_create_lock(session_id)

    def release_idle_create_locks(self) -> None:
        """回收所有空闲的创建互斥（关闭/会话删除时调用，幂等）。"""
        for session_id in list(self.create_locks):
            self._drop_idle_create_lock(session_id)

    def _drop_idle_create_lock(self, session_id: str) -> bool:
        lock = self.create_locks.get(session_id)
        if lock is None:
            return False
        # 有人持有或排队时移除会让后续请求另建一把锁，破坏同会话互斥，必须跳过。
        if lock.locked() or getattr(lock, "_waiters", None):
            return False
        self.create_locks.pop(session_id, None)
        return True

    def _trim_create_locks(self, *, keep: str | None = None) -> None:
        if len(self.create_locks) <= MAX_CREATE_LOCKS:
            return
        for session_id in list(self.create_locks):
            if len(self.create_locks) <= MAX_CREATE_LOCKS:
                break
            if session_id == keep:
                continue
            self._drop_idle_create_lock(session_id)


def create_app(
    settings: Settings | None = None,
    *,
    runtime: Runtime | None = None,
    control_token: str | None = None,
    request_stop: Callable[[], None] | None = None,
    desktop_notify: bool = False,
) -> FastAPI:
    """创建 HTTP 应用。

    `control_token` / `request_stop` 只由独立后端入口传入：前者启用唯一一个
    本机控制面停止端点（仍要求回环请求 + 令牌），后者把"停止"接到 uvicorn 的
    `should_exit`。测试与嵌入式调用不传，控制端点不存在。

    `desktop_notify=True` 时装配 Runtime 会注册系统通知渠道（目前仅 Windows Toast）；
    只有真实后端入口（`server.run_backend`）按 `UA_OS_NOTIFY` 传入，测试与嵌入式
    调用保持默认关闭，避免测试跑出真实弹窗。
    """
    state = AppState(settings or Settings.load())
    meter = _ResourceMeter()

    def _workspace_route_blocker(session_id: str) -> str | None:
        if any(item["session_id"] != session_id for item in _workspace_occupants(state)):
            return "其他会话或后台任务正在运行，不能切换共享工作区"
        return None

    def _change_root_blocker(session_id: str, target: str | None = None) -> str | None:
        """挂载、创建工作树都在切换的最后一刻核对，正常恢复原项目不走新根授权。"""
        if get_runtime().unified_tasks.workspace_change_blocked(session_id, target):
            return "会话仍有未结束的任务，请先完成或取消任务。"
        return _workspace_route_blocker(session_id)

    state.desktop_notify = desktop_notify
    # 语音交互服务：只用 Settings 构造，引擎在首次 WS / TTS 时懒加载（status 不加载模型）。
    state.voice = VoiceService(state.settings)

    # FIX-02：管理面凭据。独立后端形态复用 control_token（与 /control/stop 同源，
    # 已写入数据目录 backend.json，该文件在工作区之外，普通工作区读文件工具拿不到）；
    # 嵌入式/测试形态不传 control_token，这里生成一次性随机值，不写盘、不打日志。
    # 控制头只用于本地脚本与桌面引导；浏览器持有独立、可撤销的随机凭据。
    admin_token = control_token or secrets.token_urlsafe(32)
    state.admin_token = admin_token
    embedded_auth: AuthorizationService | None = None

    def identity_service() -> AuthorizationService:
        nonlocal embedded_auth
        rt = state.runtime or runtime
        if rt is not None:
            return rt.authorization
        # 未进入 lifespan 的嵌入式客户端只在实际换票时惰性装配；不另建用户库。
        if embedded_auth is None:
            embedded_auth = AuthorizationService(state.settings.data_dir / "authorization.json")
        return embedded_auth

    def _require_admin(request: Request) -> None:
        _require_loopback_client(request)
        require_admin_token(request, admin_token)

    _ADMIN = [Depends(_require_admin)]
    _ADMIN_SESSION = _ADMIN
    _ADMIN_WITH_ORIGIN = [Depends(_require_trusted_origin), *_ADMIN_SESSION]

    async def _resume_approval_execution(record: Any) -> None:
        """FIX-03 + B5：批准原审批后的受控续跑。

        顺序：绑定校验 → 既有证据核验 → 副作用阶段判定 → 才决定是否驱动新轮次。
        结果未知、失败通知、已成功未落盘都不重放工具，只补状态或只重试通知。
        """
        rt = state.runtime
        if rt is None:
            return
        session_id = record.session_id
        task_id = record.task_id
        notifier = getattr(rt, "notifications", None)

        async def _notify_executed(intent: Any, evidence: str) -> None:
            """通知失败只重试通知；dedupe 键含任务/审批版本/事件/渠道。"""
            if notifier is None:
                return
            from universal_agent.notification.contracts import (
                DeliveryState,
                NoticeAction,
                NoticePriority,
                NoticeSource,
                NoticeType,
                build_dedupe_key,
            )
            from universal_agent.notification.service import NoticeRequest

            dedupe_key = build_dedupe_key(
                NoticeSource.TASK,
                NoticeType.TASK_COMPLETED,
                task_id=task_id or record.id,
                session_id=session_id,
                approval_id=record.id,
                event_id=intent.id,
                discriminator=(
                    f"resume:{getattr(record, 'version', 1)}:"
                    f"{getattr(intent, 'version', 1)}:"
                    f"{getattr(intent, 'rule_version', '')}:inapp"
                ),
            )
            created = await notifier.raise_notice(
                NoticeRequest(
                    source=NoticeSource.TASK,
                    type=NoticeType.TASK_COMPLETED,
                    title="恢复任务已完成",
                    body=f"审批后操作 {record.tool} 已有成功执行证据（{evidence}）",
                    priority=NoticePriority.P2,
                    task_id=task_id or record.id,
                    session_id=session_id,
                    approval_id=record.id,
                    event_id=intent.id,
                    channels=["inapp"],
                    actions=[NoticeAction.VIEW_TASK, NoticeAction.CONTINUE_TASK],
                    attention={"status": "emitted", "source": "resume_approval"},
                )
            )
            if created is not None:
                return
            store = getattr(notifier, "_store", None)
            existing = store.get_by_dedupe(dedupe_key) if store is not None else None
            if existing is not None and existing.delivery is DeliveryState.FAILED:
                await notifier.retry_failed(existing.id)

        intents = [
            item
            for item in rt.authorization.pending_resumes(session_id=session_id)
            if item.approval_id == record.id
        ]
        if not intents:
            return
        # 1) 绑定校验：version/过期时间/规则版本缺一不可，失配即拒绝（不默许）。
        bound: list[Any] = []
        for intent in intents:
            error = rt.authorization.resume_binding_error(intent)
            if error is not None:
                await rt.authorization.mark_resume(
                    intent.id, ResumeStatus.BLOCKED, reason=f"resume binding rejected: {error}"
                )
                continue
            bound.append(intent)
        if not bound:
            return
        # 2) 紧急停止 / 任务状态：被取消、归档的任务不得续跑。
        if rt.authorization.emergency:
            for intent in bound:
                await rt.authorization.mark_resume(
                    intent.id, ResumeStatus.BLOCKED, reason="emergency stop"
                )
            return
        if task_id is not None:
            task = rt.unified_tasks.get(task_id)
            if task is not None and task.status.value in ("cancelled", "archived"):
                for intent in bound:
                    await rt.authorization.mark_resume(
                        intent.id, ResumeStatus.BLOCKED, reason="task not active"
                    )
                return
        async with state.lock(session_id):
            try:
                _log, agent = await _resident(rt, session_id, rebind=True)
            except Exception:
                for intent in bound:
                    await rt.authorization.mark_resume(
                        intent.id, ResumeStatus.BLOCKED, reason="session unavailable"
                    )
                return
            # 3) 既有成功证据：已执行但未落盘时只补状态 + 通知，禁止再次执行。
            remaining: list[Any] = []
            for intent in bound:
                current = rt.authorization.get_resume(intent.id)
                if current is None or current.status is not ResumeStatus.PENDING:
                    continue
                evidence = resume_execution_evidence(
                    _log.events,
                    since_seq=0,
                    tool_call_id=intent.tool_call_id,
                    since_ts=intent.created_at,
                )
                if evidence is not None:
                    await rt.authorization.mark_resume(
                        intent.id, ResumeStatus.EXECUTED, reason=evidence
                    )
                    await _notify_executed(intent, evidence)
                    continue
                # 4) 副作用阶段：有 start 或任何结果都视为未知/已尝试，禁止自动重放。
                dispatch = resume_dispatch_state(
                    _log.events,
                    tool_call_id=intent.tool_call_id,
                    since_ts=intent.created_at,
                )
                if dispatch in ("UNKNOWN", "ATTEMPTED"):
                    await rt.authorization.mark_resume(
                        intent.id,
                        ResumeStatus.BLOCKED,
                        reason=f"outcome unknown ({dispatch}); verify idempotency before retry",
                    )
                    continue
                remaining.append(intent)
            if not remaining:
                return
            if agent.status is not AgentStatus.IDLE:
                # 会话正忙：不抢写，留待下次 driver 扫描或用户交互再推进。
                return
            # 取锁、装配和证据补记期间绑定可能已改变；旧审批不得带进新任务或另一项目。
            current_task = rt.unified_tasks.current_for_session(session_id)
            live_intents = {i.id for i in rt.authorization.pending_resumes(session_id=session_id)}
            if (
                rt.authorization.emergency
                or (current_task.id if current_task else None) != task_id
                or (
                    task_id is not None
                    and rt.unified_tasks.dispatch_for_session(session_id) is not current_task
                )
                or (
                    current_task is not None
                    and current_task.status.value not in ("active", "blocked")
                )
                or (
                    current_task is not None
                    and not task_workspace_matches(rt, _log, current_task.links.workspace)
                )
                or any(
                    i.id not in live_intents
                    or i.task_id != task_id
                    or rt.authorization.resume_binding_error(i) is not None
                    for i in remaining
                )
            ):
                for intent in remaining:
                    item = rt.authorization.get_resume(intent.id)
                    if item and item.status is ResumeStatus.PENDING:
                        await rt.authorization.mark_resume(
                            intent.id,
                            ResumeStatus.BLOCKED,
                            reason="task or approval binding changed",
                        )
                return
            # 5) 仅对明确未执行的调用注入续跑指令；证据水位排除等待审批那次旧调用。
            baseline_seq = _log.next_seq
            lines = ["上一步操作已获用户批准，请继续执行原任务。", f"操作：{record.tool}"]
            if task_id is not None:
                lines[0] = f"统一任务 {task_id}：上一步操作已获批准，请继续完成原任务。"
            if record.tool_call_id:
                lines.append(f"原工具调用标识：{record.tool_call_id}")

            async def record_success(_result: TurnResult | None = None) -> None:
                # 必须在终态结算作废剩余恢复意图之前，凭真实工具证据登记本次结果。
                for intent in remaining:
                    current = rt.authorization.get_resume(intent.id)
                    if current is None or current.status is not ResumeStatus.PENDING:
                        continue
                    evidence = resume_execution_evidence(
                        _log.events, since_seq=baseline_seq, tool_call_id=intent.tool_call_id
                    )
                    if evidence is not None:
                        await rt.authorization.mark_resume(
                            intent.id, ResumeStatus.EXECUTED, reason=evidence
                        )
                        await _notify_executed(intent, evidence)

            if current_task is not None:
                try:
                    report = await dispatch_unified_turn(
                        runtime=rt,
                        log=_log,
                        agent=agent,
                        task=current_task,
                        action="dispatch_approval",
                        message="\n".join(lines),
                        after_turn=record_success,
                        claim_block=_proactive_claim_gate(rt),
                    )
                except (OSError, TaskManagementError):
                    report = None
                if report is None or not report.ran:
                    for intent in remaining:
                        item = rt.authorization.get_resume(intent.id)
                        if item and item.status is ResumeStatus.PENDING:
                            await rt.authorization.mark_resume(
                                intent.id,
                                ResumeStatus.BLOCKED,
                                reason="task dispatch unconfirmed; verify budget and execution record",
                            )
                    return
            else:
                agent.send("\n".join(lines), source=DRIVER_INBOX_SOURCE, task_id=task_id)
                await agent.run_turn()
                await record_success()

    async def _append_session_note(session_id: str, text: str, source: str = "reminder") -> bool:
        """把一条内部注记写进会话日志：复用常驻 log，没有就独占加载后追加。

        只在持有每会话锁时写。常驻 Agent 缓存着它自己的 log 对象（见 `_resident`），
        另开一份会从旧 seq 续写、事件流出现重复 seq；所以缓存命中时写缓存的那份，
        没命中才加载（并顺手修复半开现场，与 `_resident` 新建分支的约束一致）。
        """
        rt = state.runtime
        if rt is None:
            return False
        async with state.lock(session_id):
            async with state.create_lock(session_id):
                cached = state.residents.get(session_id)
                if cached is not None:
                    log, agent = cached
                    if agent.status is not AgentStatus.IDLE:
                        return False
                else:
                    try:
                        log = await _open(rt, session_id, recover=True)
                    except HTTPException:
                        return False
                log.developer_message(text, source=source)
                await log.flush(durable=True)
                return True

    async def _safe_append_session_note(
        session_id: str, text: str, source: str = "reminder"
    ) -> bool:
        try:
            return await _append_session_note(session_id, text, source)
        except Exception:
            _LOGGER.exception("session note write failed (session=%s)", session_id)
            return False

    async def _note_session(session_id: str, text: str, source: str = "reminder") -> bool:
        """`Runtime.session_noter` 钩子：会话正忙时等这一轮结束再补写，绝不抢写。"""
        if state.runtime is None:
            return False
        if state.lock(session_id).locked():
            # 轮次进行中：log 由 loop 独占写；排到锁后再写，不阻塞通知派发。
            task = asyncio.create_task(_safe_append_session_note(session_id, text, source))
            state.note_tasks.add(task)
            task.add_done_callback(state.note_tasks.discard)
            return True
        return await _safe_append_session_note(session_id, text, source)

    # 只记录此刻持有常驻写权的原认领，非第二份调度状态；退出即释放。
    scheduled_writers: dict[str, TriggerRecord] = {}

    def _scheduled_approval_valid(item: ApprovalRecord) -> bool:
        rt = state.runtime
        sid = item.session_id
        trigger = scheduled_writers.get(sid)
        cached = state.residents.get(sid)
        return bool(
            rt
            and trigger
            and cached
            and item.must_confirm
            and not item.task_id
            and item.schedule_trigger_id == trigger.id
            and item.execution_root == trigger.payload.get("execution_root")
            and item.source_session_id == trigger.payload.get("created_by")
            and state.runners.get(sid) is cached[1]
            and not cached[1].cancel_token.cancelled
            and state.lock(sid).locked()
            and rt.scheduled_current(cached[0], trigger)
        )

    async def _send_session_message(
        target_session: str, text: str, from_session: str, scheduled: TriggerRecord | None = None
    ) -> dict[str, Any]:
        """`Runtime.session_sender` 钩子：向同工作区另一会话投递一条用户消息并运行一轮。

        与 `_note_session` 同一条约束：同一会话只能有一个写入者，所以复用 `_resident`
        缓存里的 log/agent；锁用 `state.lock`（目标会话的锁，与 API turn/后台驱动/心跳
        共用同一把）。目标正在运行时直接报 busy，不排队等待——避免父会话的工具调用被
        另一个长轮次挂住。异常一律收敛成结果字典，不向工具层抛。
        """
        rt = state.runtime
        if rt is None:
            return {"ok": False, "error": "unavailable"}
        locks = [state.lock(target_session)]
        if scheduled and from_session != target_session:
            locks.append(state.lock(from_session))
        if any(lock.locked() for lock in locks):
            return {"ok": False, "error": "busy"}
        try:
            async with contextlib.AsyncExitStack() as held:
                for lock in locks:
                    if lock.locked():
                        return {"ok": False, "error": "busy"}
                    await held.enter_async_context(lock)
                if scheduled:
                    if (
                        scheduled.delivery_session_id != target_session
                        or scheduled.payload.get("created_by") != from_session
                        or scheduled.payload.get("prompt") != text
                        or not scheduled.payload.get("execution_root")
                        or scheduled.payload.get("execution_root")
                        != await rt.schedule_root(from_session, target_session)
                    ):
                        return {"ok": False, "error": "workspace_mismatch"}
                    if target_session in state.runners or from_session in state.runners:
                        return {"ok": False, "error": "busy"}
                log, agent = await _resident(
                    rt,
                    target_session,
                    background=scheduled is not None,
                    scheduled=scheduled,
                    bus=TypedEventBus() if scheduled else None,
                )
                if agent.status is not AgentStatus.IDLE:
                    return {"ok": False, "error": "busy"}
                if scheduled and (
                    not _resident_idle(target_session, agent)
                    or not agent.inbox.empty()
                    or not rt.scheduled_current(log, scheduled)
                ):
                    return {"ok": False, "error": "busy"}
                if not scheduled:
                    ran, result = await rt._run_session_message_turn(log, agent, text)
                    if not ran:
                        return {"ok": False, "error": "task_dispatch_refused"}
                    return {
                        "ok": True,
                        "session_id": target_session,
                        "reason": str(result.reason) if result is not None else "no_turn",
                        "text": (result.text if result is not None else "")[:500],
                        "from_session": from_session,
                    }
                baseline = log.next_seq
                item = agent.send(text, source="schedule")
                if scheduled:
                    state.runners[target_session] = agent
                    scheduled_writers[target_session] = scheduled
                try:
                    result = await agent.run_turn()
                    if scheduled:
                        await log.flush(durable=True)
                        if (
                            result
                            and str(result.reason) == "completed"
                            and not _scheduled_turn_confirmed(log, baseline, result.turn)
                        ):
                            return {"ok": False, "error": "turn_tools_failed"}
                finally:
                    if scheduled:
                        agent.inbox.discard_scheduled(item)
                        if scheduled_writers.get(target_session) is scheduled:
                            scheduled_writers.pop(target_session, None)
                        if state.runners.get(target_session) is agent:
                            state.runners.pop(target_session, None)
                return {
                    "ok": True,
                    "session_id": target_session,
                    "reason": str(result.reason) if result is not None else "no_turn",
                    "text": (result.text if result is not None else "")[:500],
                    "from_session": from_session,
                }
        except HTTPException as exc:
            if scheduled:
                return {"ok": False, "error": "busy" if exc.status_code == 409 else "unavailable"}
            return {"ok": False, "error": f"http_{exc.status_code}"}
        except Exception as exc:
            if scheduled:
                _LOGGER.warning("scheduled send failed (%s): %s", scheduled.id, type(exc).__name__)
                return {"ok": False, "error": "delivery_unconfirmed"}
            _LOGGER.exception("session send failed (target=%s)", target_session)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # 统一生命周期：装配 Runtime → 登记启用的后台组件 → 一次性启动。
        # 任何一步失败都要把已创建的 Runtime 收干净（事件循环/连接/存储句柄不泄漏）。
        rt = runtime or await Runtime.create(state.settings, desktop_notify=state.desktop_notify)
        nonlocal embedded_auth
        embedded_auth = None
        state.runtime = rt
        # 编排台账统一：Runtime 自建/持有的 `orchestration` 与 AppState 共用同一实例，
        # 使 HTTP 接口、监督器与内置 `orchestration_*` 工具看到同一份事实（否则工具写进
        # Runtime 的独立 SQLite，监督器/界面在另一份里永远看不到）。预建实例随即关闭。
        runtime_orchestration = getattr(rt, "orchestration", None)
        if isinstance(runtime_orchestration, OrchestrationStore):
            previous_orchestration = state.orchestration
            state.orchestration = runtime_orchestration
            if previous_orchestration is not runtime_orchestration:
                with contextlib.suppress(Exception):
                    previous_orchestration.close()
        # 重启对账（P0）：上一个进程遗留的 `dispatched` 尝试已无人收尾，按 `lost` 结算并
        # 让任务回到可重试/可熔断轨道；存储异常不阻止服务启动。
        try:
            state.orchestration.reconcile_lost()
        except Exception:  # pragma: no cover - 存储损坏/权限异常时降级
            _LOGGER.exception("orchestration reconcile on startup failed")
        # 语音工具与 WS 语音入口共用同一份 VoiceService（模型缓存与状态一致）。
        if getattr(rt, "voice", None) is not None:
            previous_voice = state.voice
            state.voice = rt.voice
            # create_app 预建的独立实例未被 Runtime 接管：换下时释放，避免成孤儿。
            if previous_voice is not None and previous_voice is not state.voice:
                close_previous = getattr(previous_voice, "close", None)
                if callable(close_previous):
                    with contextlib.suppress(Exception):
                        close_previous()
        # 提醒到点写回会话的注记：由 API 宿主在每会话锁内复用常驻 log（见 _note_session）。
        rt.session_noter = _note_session
        # 会话互访发送：审批通过后由 API 宿主在目标会话锁内复用常驻 log/agent（见 _send_session_message）。
        rt.session_sender = _send_session_message
        # P1-B：API 是交互宿主，`ask_user` 的等待表在这里才允许挂起等待用户回答；
        # CLI/测试默认 `question_host=False`，`ask_user` 立即 fail-closed。
        rt.question_host = True

        # P1-C1 隔离工作区：`worktree_manage` 经 `Runtime.switch_workspace` 切换共享
        # `Workspace` 根之后，宿主只把该会话**常驻** `(log, agent)` 里 `log.meta.cwd`
        # 这一个内存字段同步到新根——否则下一次请求的 `_assert_workspace(log)` 会因
        # 会话 cwd 与当前工作区不一致而 409（`WORKSPACE_MISMATCH`）。落盘 meta 由
        # `WorktreeManager` 自己写（`update_meta`），这里不重复 IO；不淘汰常驻、不动
        # `state.stale`、也不触碰正在跑的 turn（它读的是已切好根的共享 `Workspace`）。
        def _workspace_routed(session_id: str, path: str) -> None:
            resident = state.residents.get(session_id)
            if resident is None:
                return
            log, _agent = resident
            log.meta.cwd = path

        rt.workspace_routed = _workspace_routed

        rt.workspace_route_blocker = _change_root_blocker

        # FE 产品接口层：把 Runtime 通知总线上的事件记进有界进程内历史（不落盘），
        # 供 /notices/history 回看；统一通知服务的持久化存储仍是唯一事实源。
        async def _record_notice(payload_: Any) -> None:
            data = payload_.model_dump(mode="json") if isinstance(payload_, BaseModel) else payload_
            if isinstance(data, dict):
                state.notice_history.add(EVENT_NOTICE, data)

        unsubscribe_notice = rt.notice_bus.on(EVENT_NOTICE, _record_notice)

        # P1-B：问答事件同样写入进程内通知历史（`/notices/history` 可回看；问答主流程
        # 不依赖这条旁路——前端仍以 `/sessions/{id}/questions` 轮询为准）。
        def _record_question_notice(event_type: str) -> Any:
            async def _record(payload_: Any) -> None:
                data = (
                    payload_.model_dump(mode="json")
                    if isinstance(payload_, BaseModel)
                    else payload_
                )
                if isinstance(data, dict):
                    state.notice_history.add(event_type, data)

            return _record

        unsubscribe_question_notices = [
            rt.notice_bus.on(name, _record_question_notice(name))
            for name in (EVENT_QUESTION_ASKED, EVENT_QUESTION_ANSWERED)
        ]

        # 统一审批事实源替换进程内临时 broker：重启后待审批事项仍可查询与答复。
        state.broker = rt.approvals
        rt.scheduled_sender = _send_session_message
        rt.approvals.scheduled_valid = _scheduled_approval_valid
        # FE 产品接口层：审批事件同时写入进程内通知历史（/notices/history 回看）。
        # 叠加在 TASK-09 的统一通知 hook 之上，不替换、不影响持久化通知链路。
        _base_approval_event = rt.approvals._on_approval_event

        async def _approval_event_with_history(record: Any, kind: str) -> None:
            if _base_approval_event is not None:
                result = _base_approval_event(record, kind)
                if inspect.isawaitable(result):
                    await result
            event_type = {
                "requested": EVENT_APPROVAL_REQUESTED,
                "approved": EVENT_APPROVAL_DECIDED,
                "rejected": EVENT_APPROVAL_DECIDED,
            }.get(kind)
            if event_type:
                emit_product_event(
                    state,
                    event_type,
                    {
                        "session_id": record.session_id,
                        "task_id": record.task_id,
                        "tool": record.tool,
                        "tool_call_id": record.tool_call_id,
                        "approval_id": record.id
                        if record.schedule_trigger_id
                        else record.tool_call_id,
                        "danger": str(record.danger),
                        "must_confirm": bool(record.must_confirm),
                        "approved": kind == "approved",
                        # 该 hook 只报告明确的批准或拒绝，超时不是 rejected 回调。
                        "by": "user",
                    },
                )

        rt.approvals._on_approval_event = _approval_event_with_history

        def _unsubscribe_notices() -> None:
            if rt.scheduled_sender is _send_session_message:
                rt.scheduled_sender = None
                rt.approvals.scheduled_valid = None
            unsubscribe_notice()
            for unsubscribe in unsubscribe_question_notices:
                unsubscribe()
            # 同一 Runtime 重复进入 lifespan 时恢复宿主原有钩子，避免历史回写 wrapper
            # 层层叠加，导致同一审批事件被重复记入 notice_history。
            rt.approvals._on_approval_event = _base_approval_event

        # FIX-03：重启后批准原审批时，原 turn 的 future 已随进程消失。用回调把这次
        # 批准转成一次自动续跑（复用统一任务体系与每会话锁），无需用户重发消息。
        rt.approvals._on_resume_needed = lambda record: asyncio.create_task(
            _resume_approval_execution(record)
        )
        # TASK-06：API 进程内把心跳执行宿主接到与用户消息同一把每会话锁与常驻 Agent 上，
        # 并接入交互探针；用户实时交互时后台心跳按资源策略让位。
        heartbeat = getattr(rt, "heartbeat", None)
        if heartbeat is not None:
            heartbeat.set_runner(_HeartbeatApiRunner(state))
            heartbeat.set_interaction_probe(_heartbeat_interaction_probe)

        def _close_voice() -> None:
            # 语音引擎释放（幂等）。Runtime 持有的那份已由 `Runtime.close()` 统一释放；
            # 这里再调一次兜底：既覆盖 create_app 建好、未被 Runtime 接管的独立实例，
            # 也覆盖 Runtime 关闭中途异常导致 voice 没来得及释放的情况。
            voice = state.voice
            close_voice = getattr(voice, "close", None) if voice is not None else None
            if callable(close_voice):
                with contextlib.suppress(Exception):
                    close_voice()

        supervisor_task: asyncio.Task[Any] | None = None
        try:
            # 同一个 Runtime/App 被重复进入 lifespan（测试或嵌入式）且上一轮已完整
            # 停止时，重建登记表再启动；否则保留原生命周期（首次进入为 IDLE）。
            if rt.lifecycle.state in (LifecycleState.STOPPED, LifecycleState.FAILED):
                rt.reset_lifecycle()
            # 持续任务驱动：服务在线时，active 目标的会话由后台续跑；用户发消息与该
            # 轮次共用每会话锁，不会出现两个执行者。
            lifecycle_already_running = rt.lifecycle.state is LifecycleState.RUNNING
            if state.settings.task_driver:
                driver = PersistentTaskDriver(
                    rt,
                    _ApiTaskHost(state),
                    poll_interval_s=state.settings.task_driver_poll_s,
                    max_concurrent_rounds=state.settings.task_driver_max_concurrent,
                )
                state.driver = driver
                rt.lifecycle.register(
                    "task-driver",
                    ServicePhase.TASK_EXECUTION,
                    start=driver.start,
                    stop=driver.stop,
                    begin_shutdown=driver.begin_shutdown,
                )
            # 提醒（事件生产）已在 Runtime 装配时登记；统一从这里启动，重复调用幂等。
            await rt.lifecycle.start()
            # 外部传入的 Runtime 可能已处于 RUNNING（测试/嵌入式装配），此时 lifecycle.start()
            # 是幂等的、不会启动新注册的组件。对刚注册的 driver 单独补启动，避免"装配了却
            # 不运行"的静默失效；关闭时由 rt.close() 统一停止，不重复注册。
            if lifecycle_already_running and state.driver is not None:
                state.driver.start()
            # P1 编排监督器：后台扫描就绪的带 assignee 任务并自动派发。
            supervisor_task = asyncio.create_task(_supervisor_loop())
        except BaseException:
            _unsubscribe_notices()
            state.driver = None
            state.runtime = None
            _close_voice()
            state.release_idle_create_locks()
            with contextlib.suppress(Exception):
                await _stop_supervisor(supervisor_task)
            with contextlib.suppress(Exception):
                state.orchestration.close()
            with contextlib.suppress(Exception):
                await rt.close()
            with contextlib.suppress(Exception):
                await rt.lifecycle.stop()
            raise
        try:
            yield
        finally:
            _unsubscribe_notices()
            # 统一关闭：Runtime.close 先停生命周期（先拒收新任务，再事件生产 → 任务执行），
            # 再释放执行器/MCP/存储等资源。关闭期间后台驱动不会再开新轮次。
            # Runtime.close 的资源拆卸是一次性闭锁：同一 Runtime 重复进入 lifespan 时，
            # reset_lifecycle() 换上的新登记表不会触发第二次 _perform_close，因此这里
            # 必须再幂等停一次当前 lifecycle，确保每轮注册的常驻组件都收干净。
            try:
                await rt.close()
            finally:
                try:
                    await rt.lifecycle.stop()
                finally:
                    state.driver = None
                    state.runtime = None
                    _close_voice()
                    state.release_idle_create_locks()
                    # 常驻 Codex app-server 子进程随应用退出一起收掉，不留孤儿进程。
                    with contextlib.suppress(Exception):
                        await close_codex_pool()
                    with contextlib.suppress(Exception):
                        await _stop_supervisor(supervisor_task)
                    with contextlib.suppress(Exception):
                        state.orchestration.close()

    def get_runtime() -> Runtime:
        if state.runtime is None:  # pragma: no cover - lifespan 保证
            raise HTTPException(status_code=503, detail="runtime not ready")
        return state.runtime

    objects = ObjectAccess(get_runtime)
    api = FastAPI(
        title="Universal Agent",
        version="0.1.0",
        lifespan=lifespan,
        dependencies=[Depends(objects.check_object)],
    )
    register_identity(api, state, identity_service)
    api.state.admin_token = admin_token  # 仅供可信本地装配/测试读取，不进响应体/日志

    async def _orchestration_error_handler(_request: Request, exc: Exception) -> JSONResponse:
        """编排状态错误（不满足前提的迁移）→ 带 code 的 HTTP 错误。"""
        if not isinstance(exc, OrchestrationError):  # pragma: no cover - 类型由注册表保证
            raise exc
        return JSONResponse(
            status_code=exc.status,
            content={"detail": {"code": exc.code, "message": exc.message}},
        )

    api.add_exception_handler(OrchestrationError, _orchestration_error_handler)

    @api.exception_handler(BindingUnavailable)
    async def binding_unavailable(request: Request, _exc: BindingUnavailable) -> JSONResponse:
        request.state.ua_binding_uncertain = True
        return JSONResponse(
            status_code=503,
            content={
                "detail": {
                    "code": BindingUnavailable.code,
                    "message": BindingUnavailable.message,
                }
            },
        )

    def _heartbeat_interaction_probe(session_id: str | None) -> bool:
        """用户是否正在实时交互：实时请求期间或该会话回合锁被占用。

        心跳自身执行时会持有会话锁，但它只在检查开始前调用本探针，并在自身占用
        之前判断，所以不会把自己当成用户交互而永远让位。
        """
        if state.interactive_sessions:
            return True
        if session_id is None:
            return False
        return state.lock(session_id).locked()

    @api.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    if control_token:

        @api.post("/control/stop")
        async def control_stop(request: Request) -> dict[str, str]:
            """显式停止独立后端：仅本机回环 + 控制令牌，由 uvicorn 走正常 lifespan 收尾。"""
            _require_loopback_client(request)
            presented = presented_admin_token(request, allow_cookie=False)
            if not admin_token_matches(presented, control_token):
                raise HTTPException(
                    status_code=403,
                    detail={"code": "CONTROL_TOKEN_INVALID", "message": "控制令牌不匹配"},
                )
            if request_stop is None:  # pragma: no cover - 仅防御装配错误
                raise HTTPException(status_code=503, detail="shutdown is not wired")
            request_stop()
            return {"status": "stopping"}

    @api.get("/api/admin/session")
    async def admin_session(
        request: Request,
        pair: int = Query(0, ge=0, le=1),
        code: str | None = Query(None),
        companion: int = Query(0, ge=0, le=1),
    ) -> Response:
        """唯一可信管理初始化入口：回环 + 控制凭据，或一次性配对码。

        - 默认（脚本/直连客户端）：`x-ua-control-token` 显式换发 HttpOnly cookie。
        - `?pair=1`（桌面启动器）：同上鉴权后只发一次性配对码，长期 token 不进 URL。
        - `?code=<一次性码>`（浏览器导航）：核销配对码、下发 cookie 并 302 回首页。
          静态导航与普通资源读取都不再自动授予管理权（R07）。
        - 配对码 URL 上带 `companion=1`（桌面启动器默认带，`--no-companion` 关闭）时，
          302 回首页的地址同样附 `companion=1`：双击桌面图标直接进角色模式
          （人物舞台 + 输入台），普通浏览器直连 `/` 不受影响。
        """
        _require_loopback_client(request)
        if code is not None:
            issuer = state.consume_admin_pair_code(code)
            # 带一个每次换票都不同的查询串：绕开浏览器对 `/` 的旧缓存，
            # 保证桌面重开窗口时拿到当前构建的 index.html（入口本身也配了 no-store）。
            target = f"/?ua_rev={int(time.time() * 1000)}"
            if companion:
                target += "&companion=1"
            response: Response = RedirectResponse(target, status_code=302)
            return await issue_device(
                identity_service(), request, "桌面工作台", issuer=issuer, redirect=response
            )
        require_admin_token(
            request,
            admin_token,
            allow_cookie=False,
            message="管理会话初始化需要本机回环请求与有效控制凭据",
        )
        if pair:
            return JSONResponse(
                {"status": "ok", "code": state.issue_admin_pair_code(), "expires_in": 60},
                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
            )
        return await issue_device(identity_service(), request, "本机工作台")

    @api.get("/notices")
    async def notices(request: Request) -> StreamingResponse:
        """会话外的通知长连接（主动提醒 / 命令结果 / 错误）。

        与 `/stream` 的区别：`/stream` 绑定某次发消息，用户不发消息时连接不存在；
        `/notices` 常驻订阅 Runtime 的通知总线，因此到点提醒能推给空闲的前端。
        帧格式与 `/stream` 一致（`{"type": "agent/notice", "data": {...}}`），前端可复用。
        """
        rt = get_runtime()

        async def generator() -> AsyncIterator[bytes]:
            queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
            unsubscribers = [
                rt.notice_bus.on(name, _bus_forwarder(queue, name)) for name in NOTICE_STREAM_EVENTS
            ]
            try:
                async for chunk in sse_queue_stream(
                    request, queue, timeout_s=5.0, visible=objects.notice_event_visible
                ):
                    yield chunk
            finally:
                for unsubscribe in unsubscribers:
                    unsubscribe()

        return StreamingResponse(generator(), media_type="text/event-stream")

    @api.get("/tools")
    async def tools(session_id: str | None = None) -> list[dict[str, Any]]:
        """工具六态。传 session_id 时 declared/invoked 来自该会话的 trace/事件；
        不传时 declared 退化为注册表投影、invoked=unknown，不编造调用记录。
        """
        return await _tool_state_view(get_runtime(), session_id)

    @api.get("/external-tools", dependencies=_ADMIN_WITH_ORIGIN)
    async def external_tools_status() -> dict[str, Any]:
        rt = get_runtime()
        return {
            "enabled": rt.external_tools_enabled,
            "admin_gate": bool(getattr(rt.settings, "allow_external_tools", False)),
            "servers": rt.mcp_server_statuses(),
        }

    @api.post("/external-tools", dependencies=_ADMIN_WITH_ORIGIN)
    @api.post("/settings/external-tools", dependencies=_ADMIN_WITH_ORIGIN)
    async def set_external_tools(payload: ExternalToolsToggle) -> dict[str, Any]:
        """运行期外部工具总开关（管理端点）。关闭立即拒新调用并收 MCP 子进程。"""
        rt = get_runtime()
        result = await rt.set_external_tools_enabled(payload.enabled)
        if not result.get("ok", True):
            raise HTTPException(status_code=409, detail=result.get("reason", "toggle failed"))
        return {
            **result,
            "enabled": rt.external_tools_enabled,
            "admin_gate": bool(getattr(rt.settings, "allow_external_tools", False)),
            "servers": rt.mcp_server_statuses(),
        }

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

    @api.get("/settings/effective")
    async def get_settings_effective(request: Request) -> dict[str, Any]:
        """脱敏有效配置诊断（策略/档位，无完整路径/密钥/Cookie/原始环境）。

        接线点：具体字段由 config.py 的 `Settings.diagnostic_view()` 提供；返回非
        dict 时只回 `available=false`，不回退到会泄露信息的 `settings_with_budget`。
        """
        rt = get_runtime()
        view = settings_diagnostic_view(rt)
        if view.get("available"):
            # 仅说明当前入口能否提交带项目断言的任务；写入时仍重验身份、归属和目录。
            view["project_task_binding"] = bool(
                request.client and is_loopback_host(request.client.host) and request.state.ua_live()
            )
            # 后台 _resident(..., max_steps=None) 采用这个单轮上限，不是任务总预算。
            view["background_max_steps"] = rt.settings.max_steps
            view["project_round_budget"] = True
            view["project_operation_modes"] = True
        return view

    @api.patch("/settings", dependencies=_ADMIN_WITH_ORIGIN)
    async def patch_settings(payload: SettingsPatch) -> dict[str, Any]:
        """改配置并立即重建 provider——下一轮对话就用新值，不用重启。"""
        rt = get_runtime()
        # 媒体上限独立于模型档案：models.json 存在与否都要生效。工具闭包持有上限，
        # 所以除了写 .env，还要经 `apply_media_limits` 就地替换 read_image/read_video。
        media_updates: dict[str, str] = {}
        media_values: dict[str, int] = {}
        for field, env_key in (
            ("media_max_image_bytes", "UA_MEDIA_MAX_IMAGE_BYTES"),
            ("media_max_video_bytes", "UA_MEDIA_MAX_VIDEO_BYTES"),
            ("media_max_video_frames", "UA_MEDIA_MAX_VIDEO_FRAMES"),
        ):
            value = getattr(payload, field)
            if value is None:
                continue
            if value < 1:
                raise HTTPException(status_code=400, detail=f"{env_key} 必须是正整数")
            if field == "media_max_video_frames" and value > MAX_VIDEO_FRAMES:
                raise HTTPException(
                    status_code=400, detail=f"{env_key} 不能超过 {MAX_VIDEO_FRAMES}"
                )
            media_updates[env_key] = str(value)
            media_values[field] = value
        if media_updates:
            env_path = rt.settings.env_file
            if env_path is None:
                raise HTTPException(status_code=400, detail="这个实例没有可写的 .env")
            update_env_file(env_path, media_updates)
            rt.apply_media_limits(**media_values)

        # models.json 存在时它是事实源：旧设置页改的是「默认模型」档案，两套入口一致。
        catalog = _load_catalog() if rt.models_file.exists() else None
        default = catalog.default_profile() if catalog is not None else None
        if catalog is not None and default is not None:
            update: dict[str, Any] = {}
            for field in (
                "base_url",
                "model",
                "provider",
                "session_header",
                "usage_schema",
                "timeout",
                "max_tokens",
                "images",
                "context_window",
                "max_output_tokens",
                "safety_margin_tokens",
            ):
                value = getattr(payload, field)
                if value is not None:
                    update[field] = value
            if payload.api_key:
                update["api_key"] = payload.api_key
            if not update:
                return settings_with_budget(rt)
            try:
                patched = ModelProfile.model_validate({**default.model_dump(), **update})
            except ValidationError as exc:
                raise HTTPException(status_code=400, detail=_invalid_detail(exc)) from exc
            models = [patched if item.id == default.id else item for item in catalog.models]
            updated = catalog.model_copy(update={"models": models})
            try:
                rt.apply_model_catalog(updated)
            except (ConfigError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return settings_with_budget(rt)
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

        if not updates:
            # 只改了媒体上限（上面已经应用）或没有任何可改字段：不必重建 provider。
            return settings_with_budget(rt)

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

    # ——— 多模型档案（models.json）：列表 / 增删改 / 测试连接 / 默认与辅助模型 ———

    def _load_catalog() -> ModelCatalog:
        """读当前档案表；缺文件时按 `.env` 迁移出「默认」档案（首次访问落盘）。"""
        try:
            return get_runtime().model_catalog(create=True)
        except ConfigError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    def _catalog_response(rt: Any) -> dict[str, Any]:
        try:
            return cast(dict[str, Any], rt.model_catalog_view())
        except ConfigError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    def _save_catalog(rt: Any, catalog: ModelCatalog) -> dict[str, Any]:
        """先校验并热替换、再回显；校验失败 400 且磁盘与运行时都不动。"""
        try:
            rt.apply_model_catalog(catalog)
        except (ConfigError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _catalog_response(rt)

    def _invalid_detail(exc: ValidationError) -> str:
        # 不拼 pydantic 原文：那里会带上输入值（可能是 api_key）。
        fields = sorted({".".join(str(part) for part in err["loc"]) for err in exc.errors()})
        return f"invalid model fields: {', '.join(fields) or 'unknown'}"

    @api.get("/models")
    async def list_models() -> dict[str, Any]:
        """全部模型档案（密钥只回掩码）+ 默认/辅助模型选择。"""
        return _catalog_response(get_runtime())

    @api.post("/models", dependencies=_ADMIN_WITH_ORIGIN)
    async def create_model(payload: ModelProfileCreate) -> dict[str, Any]:
        rt = get_runtime()
        catalog = _load_catalog()
        try:
            profile = ModelProfile(
                id=new_model_id(),
                name=payload.name,
                provider=payload.provider,
                base_url=payload.base_url,
                model=payload.model,
                api_key=payload.api_key or "",
                session_header=payload.session_header or "",
                usage_schema=payload.usage_schema or "openai",
                timeout=payload.timeout if payload.timeout is not None else 120.0,
                max_tokens=payload.max_tokens if payload.max_tokens is not None else 2048,
                images=bool(payload.images),
                context_window=payload.context_window or 0,
                max_output_tokens=payload.max_output_tokens or 0,
                safety_margin_tokens=payload.safety_margin_tokens or 0,
                reasoning_effort=payload.reasoning_effort or "",
                reasoning_in_output=payload.reasoning_in_output,
                temperature=payload.temperature,
            )
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=_invalid_detail(exc)) from exc
        updated = catalog.model_copy(
            update={
                "models": [*catalog.models, profile],
                # 第一条档案天然是默认模型；已有默认时不动它（新增不等于切换）。
                "default_id": catalog.default_id or profile.id,
            }
        )
        return _save_catalog(rt, updated)

    @api.patch("/models/{model_id}", dependencies=_ADMIN_WITH_ORIGIN)
    async def patch_model(model_id: str, payload: ModelProfilePatch) -> dict[str, Any]:
        rt = get_runtime()
        catalog = _load_catalog()
        profile = catalog.find(model_id)
        if profile is None:
            raise HTTPException(status_code=404, detail=f"unknown model: {model_id}")
        update = {
            key: value
            for key, value in payload.model_dump(exclude_unset=True).items()
            if value is not None
        }
        # 密钥留空 / null = 不改：GET 只回掩码，把掩码写回去等于把密钥毁掉。
        if not update.get("api_key"):
            update.pop("api_key", None)
        if not update:
            return _catalog_response(rt)
        try:
            patched = ModelProfile.model_validate({**profile.model_dump(), **update})
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=_invalid_detail(exc)) from exc
        models = [patched if item.id == model_id else item for item in catalog.models]
        return _save_catalog(rt, catalog.model_copy(update={"models": models}))

    @api.delete("/models/{model_id}", dependencies=_ADMIN_WITH_ORIGIN)
    async def delete_model(model_id: str) -> dict[str, Any]:
        rt = get_runtime()
        catalog = _load_catalog()
        if catalog.find(model_id) is None:
            raise HTTPException(status_code=404, detail=f"unknown model: {model_id}")
        remaining = [item for item in catalog.models if item.id != model_id]
        if not remaining:
            raise HTTPException(status_code=400, detail="至少保留一个模型")
        current_default = catalog.default_profile()
        if current_default is not None and current_default.id == model_id:
            raise HTTPException(status_code=409, detail="当前默认模型不能删除，请先切换默认模型")
        update: dict[str, Any] = {"models": remaining}
        if catalog.aux_id == model_id:
            update["aux_id"] = None
        return _save_catalog(rt, catalog.model_copy(update=update))

    @api.put("/models/preferences", dependencies=_ADMIN_WITH_ORIGIN)
    async def set_model_preferences(payload: ModelPreferences) -> dict[str, Any]:
        """切换默认模型 / 辅助任务模型（`aux_id=null` = 辅助任务跟随默认）。"""
        rt = get_runtime()
        catalog = _load_catalog()
        fields = payload.model_fields_set
        update: dict[str, Any] = {}
        if "default_id" in fields:
            target = catalog.find(payload.default_id)
            if target is None:
                raise HTTPException(status_code=404, detail=f"unknown model: {payload.default_id}")
            update["default_id"] = target.id
        if "aux_id" in fields:
            if payload.aux_id is None:
                update["aux_id"] = None
            else:
                aux = catalog.find(payload.aux_id)
                if aux is None:
                    raise HTTPException(status_code=404, detail=f"unknown model: {payload.aux_id}")
                update["aux_id"] = aux.id
        if not update:
            return _catalog_response(rt)
        return _save_catalog(rt, catalog.model_copy(update=update))

    @api.post("/models/{model_id}/test", dependencies=_ADMIN_WITH_ORIGIN)
    async def test_model(model_id: str) -> dict[str, Any]:
        """发一次最小补全请求验证这条档案能连上（不回显密钥）。"""
        rt = get_runtime()
        catalog = _load_catalog()
        profile = catalog.find(model_id)
        if profile is None:
            raise HTTPException(status_code=404, detail=f"unknown model: {model_id}")
        return await rt.test_model(profile)

    @api.get("/worlds")
    async def worlds() -> list[dict[str, Any]]:
        """可开关的能力组。前端用它画开关，不自己拼工具清单。"""
        return get_runtime().world_status()

    @api.post("/worlds/{name}", dependencies=_ADMIN_WITH_ORIGIN)
    async def set_world(name: str, payload: WorldToggle) -> dict[str, Any]:
        """整体开关一组工具。对**下一轮**生效，不打断正在跑的这一轮。

        MCP 组需要停止/启动子进程，走 Runtime 的异步实现，并串行化在同一
        Server 上；其他世界沿用原有同步开关。
        """
        runtime = get_runtime()
        try:
            if name.startswith("mcp:"):
                server = name.split(":", 1)[1]
                result = await runtime.set_mcp_server_enabled(server, payload.enabled)
                if not result.get("ok", True):
                    raise HTTPException(
                        status_code=409, detail=result.get("reason", "mcp toggle failed")
                    )
                return result
            return runtime.set_world_enabled(name, payload.enabled)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            # 缺配置导致这一组装不起来：409 而不是 400——请求本身没问题，是环境不满足。
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @api.get("/group-resources")
    async def group_resources() -> dict[str, Any]:
        async with meter.lock:
            await meter.restore_history(get_runtime())
            empty = {"cpu_percent": None, "memory_bytes": None}
            active: dict[tuple[str, str], tuple[int | None, str | None]] = {}
            for sid, run in state.group_runs.items():
                for member, handle in run["runners"].items():
                    pid = handle.process_id if isinstance(handle, ExternalRunHandle) else None
                    active[sid, member] = (pid, run["worktrees"].get(member))
            shared = get_codex_pool().process_ids()
            host = os.getpid()
            pids = [host, *shared, *(pid for pid, _ in active.values() if pid is not None)]
            samples = await asyncio.to_thread(meter.sample, pids)
            aggregate = {}
            for field in empty:
                values = [samples.get(pid, empty)[field] for pid in shared]
                aggregate[field] = sum(values) if values and None not in values else None
            keys = set(active)
            keys.update((sid, agent) for sid, counts in meter.usage.items() for agent in counts)
            rows = []
            for sid, member in sorted(keys):
                pid, worktree = active.get((sid, member), (None, None))
                rows.append(
                    {
                        "session_id": sid,
                        "agent_id": member,
                        "active": (sid, member) in active,
                        "tokens": meter.usage.get(sid, {}).get(member),
                        "worktree": worktree,
                        **(samples.get(pid, empty) if pid is not None else empty),
                    }
                )
            return {"host": samples.get(host, empty), "codex_shared": aggregate, "members": rows}

    @api.get("/sessions")
    async def list_sessions(request: Request) -> list[dict[str, Any]]:
        metas = await get_runtime().list_sessions()
        return [
            meta.model_dump(mode="json")
            for meta in metas
            if session_visible(request, meta.session_id)
        ]

    @api.post("/sessions", dependencies=[Depends(_require_trusted_origin)])
    async def create_session(payload: NewSession) -> dict[str, Any]:
        rt = get_runtime()
        if payload.personal and payload.workspace_root:
            raise HTTPException(
                status_code=400,
                detail="个人会话不能绑定项目工作区；请创建项目会话并显式选择工作区",
            )
        if payload.worktree and (payload.personal or not payload.workspace_root):
            raise HTTPException(
                status_code=400,
                detail="Git Worktree 需要绑定项目仓库：请先选择本机 Git 项目文件夹",
            )
        if payload.agent_id:
            _external_card(payload.agent_id)
        group_participants: list[Participant] = []
        if payload.kind == "group":
            if payload.agent_id:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "GROUP_AGENT_CONFLICT",
                        "message": "群聊会话不能同时绑定单个外部智能体；请把智能体加入参与者",
                    },
                )
            group_participants = _group_participants_from_inputs(payload.participants)
            if not group_participants:
                raise HTTPException(
                    status_code=400,
                    detail={"code": "NO_PARTICIPANT", "message": "群聊至少需要一个参与者"},
                )
            if not any(item.role == "host" for item in group_participants):
                host_index = next(
                    (
                        index
                        for index, item in enumerate(group_participants)
                        if item.agent_id == agent_group.BUILTIN_PARTICIPANT_ID
                    ),
                    0,
                )
                group_participants[host_index] = group_participants[host_index].model_copy(
                    update={"role": "host"}
                )
        elif payload.participants:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "GROUP_FIELDS_ON_CHAT",
                    "message": "只有群聊会话（kind=group）才能设置参与者",
                },
            )
        candidate: Path | None = None
        current_root = rt.execution.workspace.root
        current_route = rt.worktrees.git_route(current_root) if rt.worktrees is not None else None
        default_root = current_route[1] if current_route is not None else current_root
        if payload.workspace_root:
            allowed = {
                Path(option["path"]).resolve(): option  # noqa: ASYNC240
                for option in rt.workspace_options()
            }
            candidate = Path(payload.workspace_root).expanduser().resolve()  # noqa: ASYNC240
            option = allowed.get(candidate)
            if option is None or not option.get("exists"):
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "WORKSPACE_NOT_ALLOWED",
                        "message": "工作区不在 UA_WORKSPACES 允许列表中或目录不存在",
                        "allowed": [str(path) for path in sorted(allowed)],
                    },
                )
        elif not payload.personal:
            # 向后兼容：旧调用方 personal=false 时不传 workspace_root，沿用当前工作区。
            candidate = default_root
        if payload.worktree:
            # 会话级 Git Worktree：先做全部前置校验，再建会话，避免失败留下半成品。
            from universal_agent.bootstrap.worktree_git import git_head_commit, git_root

            if rt.worktrees is None:
                raise HTTPException(status_code=400, detail="当前运行模式不支持 Git Worktree")
            assert candidate is not None
            if git_root(candidate) != candidate:
                raise HTTPException(
                    status_code=400, detail="所选目录必须是 Git 仓库根目录，才能创建工作树"
                )
            if git_head_commit(candidate) is None:
                raise HTTPException(
                    status_code=400, detail="Git 仓库还没有有效提交，无法创建工作树"
                )
            occupants = _workspace_occupants(state)
            if occupants:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "WORKSPACE_BUSY",
                        "message": "工作区忙：无法为项目会话创建 Git Worktree",
                        "occupants": occupants,
                    },
                )
        if (
            candidate is not None
            and candidate != rt.execution.workspace.root
            and not payload.worktree
        ):
            # 不同工作区不能安全并行：忙时明确拒绝，空闲才执行与 /workspace/switch
            # 同一条白名单切换链路，不让新会话的文件/Shell 指向旧根目录。
            occupants = _workspace_occupants(state)
            if occupants:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "WORKSPACE_BUSY",
                        "message": "工作区忙：无法为项目会话切换工作区",
                        "occupants": occupants,
                    },
                )
            rt.switch_workspace(candidate)
            _drop_idle_residents()
        if payload.model_id:
            if _load_catalog().find(payload.model_id) is None:
                raise HTTPException(status_code=404, detail=f"unknown model: {payload.model_id}")
        log = await rt.new_session(
            title=payload.title,
            bind_owner=True,
            personal=payload.personal,
            cwd=candidate or default_root,
            model_id=payload.model_id or None,
            agent_id=payload.agent_id or None,
            kind=payload.kind,
            participants=group_participants if payload.kind == "group" else None,
            routing=payload.routing if payload.kind == "group" else "mention",
            turn_budget=payload.turn_budget if payload.kind == "group" else None,
        )
        if payload.worktree:
            assert rt.worktrees is not None and candidate is not None
            result = await rt.worktrees.create(
                session_id=log.meta.session_id,
                label=candidate.name or "worktree",
                reason=payload.title or "会话级 Git 工作树",
                mode="git",
                source_root=candidate,
            )
            if result.get("ok") is not True:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "WORKTREE_CREATE_FAILED",
                        "message": result.get("error") or "创建 Git 工作树失败",
                        "session_id": log.meta.session_id,
                    },
                )
            return log.meta.model_copy(update={"cwd": result["path"]}).model_dump(mode="json")
        return log.meta.model_dump(mode="json")

    @api.get("/sessions/{session_id}")
    async def get_session(session_id: str, request: Request) -> dict[str, Any]:
        rt = get_runtime()
        log = await _open(rt, session_id)
        metrics = SessionMetrics.from_events(log.events)
        assessment = assess_task(
            log.events,
            workspace=_session_workspace(log, rt),
            shell_sandbox=shell_sandbox_of(rt),
        )
        response: dict[str, Any] = {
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
            "pending_approvals": _approval_payloads(request, session_id, log),
            # P1-B：该会话当前待答的结构化问题（`ask_user` 进程内等待表；与审批分表）。
            "pending_questions": rt.questions.pending(session_id),
        }
        if log.meta.kind == "group":
            meter.record(session_id, log)
            run_state = state.group_runs.get(session_id)
            active = {pid: True for pid in ((run_state or {}).get("runners") or {})}
            response["group"] = agent_group.group_state(log.meta, log.events, active=active)
            # P0 编排投影：Run / Task / Dispatch / Gate / Message（独立 SQLite 的事实源）。
            response["orchestration"] = _orchestration_view(session_id)
        return response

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

    # —— 变更审阅流（GAP-P0-B）：列出本会话变更 / 应用待审阅提议 / 撤销 / 全部撤销 ——
    #
    # 读写口径与模型工具共用 `execution.changes` 里的同一套实现（apply_pending /
    # revert_record / revert_session_changes），这里只做 HTTP 校验与错误映射：
    # - 变更记录属于该 session：不存在与属于别的会话统一 404，不泄露别的会话；
    # - 写操作仅接受本机回环请求（并叠 Origin/Referer CSRF 守卫），与 goal 写入口同源；
    # - 应用/撤销与正在跑的 turn 互斥：回合锁被占用时返回 409，不并发改写工作区。

    def _require_change_journal() -> ChangeJournal:
        journal: ChangeJournal | None = getattr(get_runtime(), "change_journal", None)
        if journal is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "FEATURE_UNAVAILABLE",
                    "message": "change journal is not configured",
                },
            )
        return journal

    def _change_view(record: ChangeRecord) -> dict[str, Any]:
        return {
            "id": record.id,
            "path": record.path,
            "tool": record.tool,
            "status": record.status,
            "existed": record.existed,
            "backup": record.backup,
            "created_at": record.created_at,
            "bytes_before": record.bytes_before,
            "bytes_after": record.bytes_after,
            "sha_before": record.sha_before,
            "sha_after": record.sha_after,
        }

    def _change_record(journal: ChangeJournal, session_id: str, change_id: str) -> ChangeRecord:
        record = journal.get(change_id)
        if record is None or record.session_id != session_id:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": str(ErrorCode.TOOL_INVALID_ARGUMENTS),
                    "message": f"change not found: {change_id}",
                },
            )
        return record

    def _change_http_error(exc: ChangeError) -> HTTPException:
        if exc.code in (
            str(ErrorCode.FS_STALE_VERSION),
            str(ErrorCode.TOOL_FAILED),
            WORKSPACE_OWNERSHIP_MISMATCH,
            WORKSPACE_OWNERSHIP_UNKNOWN,
        ):
            status = 409
        else:
            status = 400
        return error_status(status, exc.code, exc.message)

    def _change_lock(session_id: str) -> asyncio.Lock:
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(status_code=409, detail="session is already running a turn")
        return lock

    @api.get("/sessions/{session_id}/changes")
    async def list_session_changes(session_id: str) -> dict[str, Any]:
        """列出该会话在变更台账里的全部记录（含 pending / applied / discarded / reverted）。"""
        rt = get_runtime()
        await _open(rt, session_id)
        journal = _require_change_journal()
        records = journal.list_records(session_id=session_id)
        return {"changes": [_change_view(record) for record in records]}

    @api.post("/sessions/{session_id}/changes/revert-all")
    async def revert_all_session_changes(
        session_id: str, request: Request, payload: ChangeForceRequest | None = None
    ) -> dict[str, Any]:
        """按时间倒序撤销本会话全部已应用变更；遇第一条失败即停并如实报告 failed/remaining。"""
        _require_loopback_client(request)
        _require_trusted_origin(request)
        rt = get_runtime()
        journal = _require_change_journal()
        await _open(rt, session_id)
        force = bool(payload.force) if payload is not None else False
        lock = _change_lock(session_id)
        async with lock:
            return await revert_session_changes(
                rt.execution.workspace, journal, session_id, force=force
            )

    @api.post("/sessions/{session_id}/changes/{change_id}/apply")
    async def apply_session_change(
        session_id: str, change_id: str, request: Request
    ) -> dict[str, Any]:
        """应用一条待审阅提议；文件在提议后被改过返回 409 FS_STALE_VERSION。"""
        _require_loopback_client(request)
        _require_trusted_origin(request)
        rt = get_runtime()
        journal = _require_change_journal()
        await _open(rt, session_id)
        lock = _change_lock(session_id)
        async with lock:
            record = _change_record(journal, session_id, change_id)
            try:
                result = await apply_pending(
                    rt.execution.workspace, journal, record, session_id=session_id
                )
            except ChangeError as exc:
                raise _change_http_error(exc) from exc
            return dict(result)

    @api.post("/sessions/{session_id}/changes/{change_id}/revert")
    async def revert_session_change(
        session_id: str,
        change_id: str,
        request: Request,
        payload: ChangeForceRequest | None = None,
    ) -> dict[str, Any]:
        """撤销单条变更：pending 丢弃（不改盘）；applied 回滚；stale 未 force 返回 409。"""
        _require_loopback_client(request)
        _require_trusted_origin(request)
        rt = get_runtime()
        journal = _require_change_journal()
        await _open(rt, session_id)
        force = bool(payload.force) if payload is not None else False
        lock = _change_lock(session_id)
        async with lock:
            record = _change_record(journal, session_id, change_id)
            try:
                result = await revert_record(
                    rt.execution.workspace,
                    journal,
                    record,
                    session_id=session_id,
                    force=force,
                )
            except ChangeError as exc:
                raise _change_http_error(exc) from exc
            return dict(result)

    # —— 群聊（Agent Hub M2/M3）：参与者校验、派发执行器与写任务 ——

    def _group_http_error(exc: GroupError) -> HTTPException:
        return HTTPException(status_code=exc.status, detail=exc.detail())

    def _orchestration_view(session_id: str) -> dict[str, Any]:
        """编排投影（只读）：读取异常降级为空视图，不让编排库故障拖垮会话详情。"""
        try:
            return state.orchestration.run_view(session_id)
        except Exception:  # pragma: no cover - 存储损坏/权限异常时降级
            _LOGGER.exception("orchestration view failed: %s", session_id)
            return {"run": None, "tasks": [], "gates": [], "questions": [], "messages": []}

    def _orch_run(session_id: str, *, objective: str) -> dict[str, Any]:
        return state.orchestration.ensure_run(session_id, objective=objective)

    def _require_group_log(log_obj: Any) -> None:
        if getattr(log_obj.meta, "kind", "chat") != "group":
            raise HTTPException(
                status_code=400,
                detail={"code": "NOT_GROUP_SESSION", "message": "该会话不是群聊会话"},
            )

    def _group_participants_from_inputs(
        inputs: Sequence[GroupParticipantInput],
    ) -> list[Participant]:
        if len(inputs) > agent_group.MAX_GROUP_PARTICIPANTS:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "TOO_MANY_PARTICIPANTS",
                    "message": f"群聊最多 {agent_group.MAX_GROUP_PARTICIPANTS} 个参与者",
                },
            )
        participants: list[Participant] = []
        seen: set[str] = set()
        for item in inputs:
            raw = (item.agent_id or "").strip()
            try:
                kind, value = agent_group.participant_agent(raw)
            except GroupError as exc:
                raise _group_http_error(exc) from exc
            if raw == agent_group.BUILTIN_PARTICIPANT_ID:
                name = (item.name or "").strip() or agent_group.BUILTIN_PARTICIPANT_NAME
            elif kind == "cli" and raw == agent_group.cli_participant_id(value):
                card, _executable = _external_card(value)
                name = (item.name or "").strip() or str(card.get("name") or value)
            else:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "INVALID_PARTICIPANT",
                        "message": (
                            f"群聊参与者只能是 builtin:amo 或 cli:<智能体 id>：{item.agent_id}"
                        ),
                    },
                )
            if raw in seen:
                raise HTTPException(
                    status_code=400,
                    detail={"code": "DUPLICATE_PARTICIPANT", "message": f"参与者重复：{raw}"},
                )
            seen.add(raw)
            if item.model is not None and raw not in {"cli:codex", "cli:claude-code"}:
                raise HTTPException(status_code=400, detail="仅 Codex 和 Claude Code 支持外部模型")
            participants.append(
                Participant(agent_id=raw, name=name, role=item.role, model=item.model)
            )
        return participants

    def _group_output_sessions(log_obj: Any) -> list[str]:
        """群聊各参与者输出子会话 id（去重保序，审批聚合与展示用）。"""
        sessions: list[str] = []
        for event in log_obj.events:
            if event.type is not SessionEventType.GROUP_TURN:
                continue
            sub = event.data.get("output_session")
            if isinstance(sub, str) and sub and sub not in sessions:
                sessions.append(sub)
        return sessions

    def _group_approval_sessions(session_id: str, log_obj: Any) -> list[str]:
        """审批聚合范围：历史输出子会话 + 当前在途参与者的输出子会话。

        在途子会话要等回合结束才会写入 GROUP_TURN，这里从运行态补上，否则参与者
        在回合中途发起的审批（例如 Codex app-server 的 requestApproval）在群聊里
        看不到，会卡死在等人批准。
        """
        sessions = _group_output_sessions(log_obj)
        run_state = state.group_runs.get(session_id) or {}
        active = run_state.get("output_sessions") or {}
        for sub in active.values():
            if isinstance(sub, str) and sub and sub not in sessions:
                sessions.append(sub)
        return sessions

    def _external_approval_handler(session_id: str, label: str, workdir: Path | None) -> Any:
        """外部智能体（Codex app-server）的审批请求 → 统一审批服务（等用户决议）。

        请求挂在子会话名下、由群聊/会话的审批聚合展示；用户批准回 accept，拒绝或
        等待超时按 fail-closed 回 decline（审批服务超时即拒绝）。
        """

        async def handle(method: str, params: Mapping[str, Any]) -> bool:
            item_id = params.get("itemId") or params.get("approvalId")
            turn_id = params.get("turnId")
            call_id = str(item_id or f"codex-{turn_id or 'turn'}-{method.rsplit('/', 1)[-1]}")
            is_patch = "fileChange" in method or "Patch" in method
            command = params.get("command")
            raw_reason = params.get("reason")
            reason_text = raw_reason if isinstance(raw_reason, str) and raw_reason else method
            arguments: dict[str, Any] = dict(params)
            arguments["method"] = method
            if isinstance(command, list):
                arguments["command"] = " ".join(str(part) for part in command)
            request = ApprovalRequest(
                session_id=session_id,
                tool_call_id=call_id,
                tool="apply_patch" if is_patch else "shell",
                arguments=arguments,
                danger=DangerLevel.WRITE if is_patch else DangerLevel.EXEC,
                reason=f"{label}（外部智能体）请求批准：{reason_text}",
                execution_root=str(workdir) if workdir else None,
                source_member=label,
                source_session_id=session_id,
            )
            outcome = await state.broker.approve(request)
            return bool(outcome.approved)

        return handle

    async def _group_participant_session(
        rt: Runtime,
        session_id: str,
        log_obj: Any,
        *,
        participant_id: str,
        card_id: str | None,
        title: str,
        workdir: Path | None,
    ) -> Any:
        """取该参与者在群聊里的固定输出子会话；没有或不可用则新建。

        固定子会话让外部 CLI 的线程 id（`meta.agent_thread`）能续聊：Codex
        app-server 按参与者复用同一线程，Claude Code 走 `--resume`，不再每轮
        新建子会话、每轮冷启动。子会话必须属于本群、同一外部智能体，否则新建。
        """
        previous: str | None = None
        for event in reversed(log_obj.events):
            if event.type is not SessionEventType.GROUP_TURN:
                continue
            data = event.data if isinstance(event.data, Mapping) else {}
            if data.get("participant") != participant_id:
                continue
            output = data.get("output_session")
            if isinstance(output, str) and output and output != session_id:
                previous = output
                break
        # Check identity before resume_session, which can repair and append to a log.
        if previous is not None:
            try:
                prior = await rt.store.read_meta(SessionId(previous))
            except (SessionError, FileNotFoundError, KeyError):
                prior = None
            if (
                prior is not None
                and prior.kind != "group"
                and prior.agent_id == card_id
                and prior.parent_session == session_id
                and prior.cwd
                and Path(prior.cwd) == Path(workdir or rt.settings.workspace)
            ):
                existing = await rt.resume_session(previous)
                # The built-in agent uses its own log's profile, not the parent log.
                if card_id is None and existing.meta.model_id != log_obj.meta.model_id:
                    updated = existing.meta.model_copy(update={"model_id": log_obj.meta.model_id})
                    await rt.store.update_meta(updated)
                    existing.set_meta(updated)
                return existing
        return await rt.new_session(
            title=title,
            cwd=workdir,
            parent_session=session_id,
            readonly=True,
            model_id=log_obj.meta.model_id,
            agent_id=card_id,
        )

    def _group_plan(
        meta: Any,
        events: Sequence[Any],
        prompt: str,
        *,
        targets: Sequence[str] | None,
        routing: str | None,
    ) -> tuple[str, list[str]]:
        if agent_group.group_paused(events):
            raise GroupError("GROUP_PAUSED", "群聊已全体暂停，请先恢复后再派发", status=409)
        if agent_group.remaining_budget(meta, events) <= 0:
            raise GroupError("GROUP_BUDGET_EXHAUSTED", "群聊轮次预算已耗尽", status=409)
        effective_routing = routing or meta.routing or "mention"
        resolved = agent_group.select_targets(
            prompt,
            meta.participants,
            routing=effective_routing,
            explicit_targets=targets or None,
        )
        return effective_routing, resolved

    def _group_participant_mode(
        participant: Participant,
        tasks: Sequence[dict[str, Any]],
        requested: str | None,
    ) -> str:
        """本次调用的权限模式：显式 mode 优先；否则只有持有效写任务时才写。"""
        if requested == "readonly":
            return "readonly"
        if requested == "write":
            return "write"
        if participant.mode == "write":
            claimed = agent_group.active_task_for_participant(
                tasks, participant.agent_id, statuses=frozenset({"claimed"})
            )
            if claimed is not None:
                return "write"
        return "readonly"

    def _group_repo_root(rt: Runtime, log_obj: Any) -> Path:
        """写任务/合并的仓库根校验：必须是当前执行根，且会话工作区一致。"""
        repo = Path(rt.execution.workspace.root).resolve()
        session_root = _session_workspace(log_obj, rt)
        if session_root is None or Path(session_root).resolve() != repo:
            raise GroupError(
                "WORKSPACE_MISMATCH",
                "群聊会话工作区与当前执行根不一致：写任务与合并必须在同一仓库根目录内进行",
                status=409,
                details={
                    "session_workspace": str(session_root) if session_root else "",
                    "current_workspace": str(repo),
                },
            )
        if git_root(repo) != repo:
            raise GroupError("NOT_GIT_REPO", "写任务需要工作区是一个 Git 仓库根目录", status=400)
        if git_head_commit(repo) is None:
            raise GroupError(
                "NO_BASE_COMMIT", "Git 仓库还没有有效提交，无法创建写任务 worktree", status=400
            )
        return repo

    async def _run_group_participant(
        rt: Runtime,
        session_id: str,
        log: Any,
        *,
        participant: Participant,
        prompt: str,
        dispatch_id: str,
        routing: str,
        mode: str,
        emit: Callable[[str, Any], Awaitable[None]],
        run_state: dict[str, Any],
        write_lock: asyncio.Lock | None = None,
        orch_dispatch_id: str | None = None,
        write_task: bool = False,
        extra_prompt: str | None = None,
    ) -> dict[str, Any]:
        """执行一位参与者的群聊轮次：完整过程落输出子会话，只把答复写回群聊日志。"""
        pid = participant.agent_id
        pname = participant.name or agent_group.default_participant_name(pid)
        card_id = agent_group.cli_agent_of(pid)
        builtin = agent_group.is_builtin_participant(pid)
        if not builtin and card_id is None:
            raise GroupError("INVALID_PARTICIPANT", f"无法识别的参与者：{pid}", status=400)
        active_task: dict[str, Any] | None = None
        if mode == "write":
            if card_id is None:
                raise GroupError(
                    "WRITE_NOT_SUPPORTED", "只有外部 CLI 参与者可以领取写任务", status=400
                )
            tasks = agent_group.tasks_from_events(log.events)
            active_task = agent_group.active_task_for_participant(
                tasks, pid, statuses=frozenset({"claimed"})
            )
            if active_task is None:
                raise GroupError(
                    "WRITE_TOKEN_REQUIRED", "该参与者没有写令牌：请先领取写任务", status=409
                )
            worktree_dir = Path(str(active_task.get("worktree") or ""))
            if not worktree_dir.is_dir():  # noqa: ASYNC240
                raise GroupError("WORKTREE_MISSING", "写任务的 worktree 不存在或已归档", status=409)
            workdir: Path | None = worktree_dir
        else:
            workdir = _session_workspace(log, rt)
            if card_id is None:
                current_root = Path(rt.execution.workspace.root).resolve()  # noqa: ASYNC240
                if workdir is None or Path(workdir).resolve() != current_root:  # noqa: ASYNC240
                    raise GroupError(
                        "WORKSPACE_MISMATCH",
                        "群聊会话工作区与当前执行根不一致，无法安全读取项目文件",
                        status=409,
                        details={
                            "session_workspace": str(workdir) if workdir else "",
                            "current_workspace": str(current_root),
                        },
                    )
        rendered = agent_group.render_group_prompt(
            prompt,
            participants=log.meta.participants,
            events=log.events,
            sender=pid,
            routing=routing,
            mode=mode,
        )
        if extra_prompt:
            # 写模式补充上下文：基线漂移提示、上轮评审意见（由派发方按任务现场计算）。
            rendered += "\n\n" + extra_prompt
        # 编排通道：worker 子进程拿到数据目录（`ua orchestration report` 据此发现本机
        # 后端与上报令牌）；派发 id 只随提示词下发，不依赖子进程环境（常驻 app-server
        # 的进程环境不能按次修改）。
        worker_env: dict[str, str] = {"UA_DATA_DIR": str(state.settings.data_dir)}
        # 编排派发绑定：传给内置 Agent 的服务袋（worker 侧工具据此拿到 dispatch_id 等）。
        dispatch_binding: dict[str, object] | None = None
        if orch_dispatch_id is not None:
            try:
                dispatch_record = state.orchestration.get_dispatch(orch_dispatch_id)
            except Exception:  # pragma: no cover - 台账读取失败不阻断群聊轮次
                dispatch_record = None
            dispatch_binding = {
                "dispatch_id": orch_dispatch_id,
                "participant": pid,
                "session_id": str(session_id),
                "task_id": (dispatch_record or {}).get("task_id"),
                "run_id": (dispatch_record or {}).get("run_id"),
            }
        if card_id is not None and orch_dispatch_id:
            rendered += (
                f"\n\n【上报通道】本次派发 id：{orch_dispatch_id}。除末尾收尾块外，也可在收工时执行：\n"
                f"ua orchestration report --dispatch {orch_dispatch_id} "
                '--outcome succeeded --summary "一句话结论" --files a.py,b.py\n'
                "（outcome 可为 succeeded / failed / blocked；files 可省略；通道上报与收尾块等价）\n"
                "若需中途向协调者确认（命令会阻塞等待答复，拿到答复后继续本次回合）：\n"
                f'ua orchestration ask --dispatch {orch_dispatch_id} --question "要确认的问题" '
                '--options "选项A,选项B"\n'
                "查看协调者/群聊发给你的消息（读取即标记已读；加 --ack 同时确认收到）：\n"
                f"ua orchestration check --dispatch {orch_dispatch_id}\n"
                "给协调者发进展或升级（收尾仍用 report/收尾块，不要把收尾当消息发）：\n"
                f"ua orchestration send --dispatch {orch_dispatch_id} --type status "
                '--subject "进展" --body "……"'
            )
        elif builtin and orch_dispatch_id:
            # 内置 worker：没有子进程 CLI，直接用进程内工具（与 CLI 通道读写同一台账）。
            rendered += (
                f"\n\n【编排通道】本次派发 id：{orch_dispatch_id}。除末尾收尾块外，也可用以下工具"
                "（与 `ua orchestration ... --dispatch` CLI 等价）：\n"
                "- orchestration_report(outcome, summary, files)：收工时上报并结算"
                "（outcome 可为 succeeded / failed / blocked；与收尾块二选一，先到者生效）；\n"
                "- orchestration_ask(question, options, timeout_s)：中途向协调者确认"
                "（阻塞等待答复，拿到后继续本次回合；超时则问题保持待答、本轮可先收尾，"
                "答复到达后会被唤醒续跑同一任务）；\n"
                "- orchestration_check(peek, ack)：查看协调者/群聊发给你的消息"
                "（默认读取即标记已读；ack=true 同时确认收到）；\n"
                "- orchestration_send(subject, body, to, type)：给协调者/群聊发进展或升级"
                "（收尾仍用 orchestration_report/收尾块，不要把收尾当消息发）。"
            )
        if builtin:
            # 群聊内置成员（含被派发为 worker 的同一成员）：协调者工具（建任务/查看状态/
            # 发消息/答复提问）。内置成员在群聊轮次里既可能被派发任务、也可能安排别人，
            # 两组工具同时给出，收尾时按上面【编排通道】用 report/收尾块即可。
            rendered += (
                "\n\n【编排工具】作为群聊内置成员，你可以用以下工具驱动本群聊的多智能体编排：\n"
                "- orchestration_task_create(spec, title, assignee, deps, task_id)：新建编排任务；"
                "assignee 填参与者引用（如 cli:codex）时，任务就绪后监督器会自动派发给它；\n"
                "- orchestration_status()：查看当前编排运行（任务/派发/提问/消息）；\n"
                "- orchestration_message_send(subject, body, to, type, reply_to)：给参与者/派发/"
                "群组发消息；reply_to 指向待答提问的提问消息时自动作为答复并唤醒 worker；\n"
                "- orchestration_answer(question_id, answer)：直接答复 worker 的待答提问。"
            )
        # 看护心跳：外部 CLI 的事件（emit）与内置 Agent 的总线事件都算进展信号，
        # 节流后刷新 Dispatch 的 last_heartbeat_at；看护据此区分"活着但无进展"与失联。
        last_beat = time.monotonic()

        def _touch_heartbeat() -> None:
            nonlocal last_beat
            if orch_dispatch_id is None:
                return
            current = time.monotonic()
            if current - last_beat < _ORCH_HEARTBEAT_MIN_INTERVAL:
                return
            last_beat = current
            try:
                state.orchestration.touch_dispatch(orch_dispatch_id)
            except Exception:  # pragma: no cover - 心跳失败不影响回合
                _LOGGER.debug("orchestration heartbeat failed: %s", orch_dispatch_id)

        async def heartbeat_emit(event_type: str, payload: Any) -> None:
            await emit(event_type, payload)
            _touch_heartbeat()

        async def heartbeat_bus_event(_payload: Any) -> None:
            _touch_heartbeat()

        sub_title = f"{(log.meta.title or '群聊')[:60]} · {pname}"
        sub = await _group_participant_session(
            rt,
            session_id,
            log,
            participant_id=pid,
            card_id=card_id,
            title=sub_title,
            workdir=workdir,
        )
        # 在途参与者先登记输出子会话：回合尚未写 GROUP_TURN 前列审批也能聚合到它。
        active_sessions = run_state.setdefault("output_sessions", {})
        active_sessions[pid] = str(sub.session_id)
        started_at = rt.clock.now().isoformat()
        handle: Any = None
        result: Any = None
        error_message: str | None = None
        unsubscribe_bus: Callable[[], None] | None = None
        try:
            if card_id is not None:
                _card, executable = _external_card(card_id)
                handle = ExternalRunHandle(card_id)
                if mode == "write":
                    run_state["worktrees"][pid] = str(workdir)
                run_state["runners"][pid] = handle
                state.runners[str(sub.session_id)] = handle
                if orch_dispatch_id is not None:
                    state.orch_runners[orch_dispatch_id] = handle
                result = await run_external_turn(
                    runtime=rt,
                    log=sub,
                    agent_id=card_id,
                    executable=executable,
                    prompt=rendered,
                    emit=heartbeat_emit,
                    handle=handle,
                    workdir=workdir,
                    write=mode == "write",
                    extra_env=worker_env,
                    approval_handler=_external_approval_handler(
                        str(sub.session_id), pname, workdir
                    ),
                    model=participant.model,
                )
            else:
                bus = TypedEventBus()
                agent = rt.agent(
                    sub,
                    approver=state.broker,
                    permission=PermissionMode.READONLY,
                    bus=bus,
                    allow_subagents=False,
                    orchestration_dispatch=dispatch_binding,
                )
                handle = agent
                run_state["runners"][pid] = handle
                state.runners[str(sub.session_id)] = handle
                if orch_dispatch_id is not None:
                    state.orch_runners[orch_dispatch_id] = handle
                unsubscribe_bus = bus.on_any(heartbeat_bus_event)
                agent.send(rendered)
                result = await agent.run_turn()
        except HTTPException as exc:
            error_message = str(exc.detail)
        except Exception as exc:  # 单个参与者失败不影响同批其他参与者
            _LOGGER.exception("group participant failed: %s", pid)
            error_message = f"{type(exc).__name__}: {exc}"
        finally:
            if unsubscribe_bus is not None:
                with contextlib.suppress(Exception):
                    unsubscribe_bus()
            if run_state["runners"].get(pid) is handle:
                run_state["runners"].pop(pid, None)
            if state.runners.get(str(sub.session_id)) is handle:
                state.runners.pop(str(sub.session_id), None)
            if orch_dispatch_id is not None and state.orch_runners.get(orch_dispatch_id) is handle:
                state.orch_runners.pop(orch_dispatch_id, None)
            if active_sessions.get(pid) == str(sub.session_id):
                active_sessions.pop(pid, None)
        text = str(getattr(result, "text", "") or "")
        status = "error"
        if result is None:
            error_message = error_message or "参与者没有返回结果"
        else:
            interrupted = bool(getattr(result, "interrupted", False))
            cancel_cause = getattr(result, "cancel_cause", None)
            result_error = getattr(result, "error", None)
            reason = getattr(result, "reason", None)
            if interrupted or cancel_cause:
                status = "aborted"
            elif result_error is not None:
                status = "error"
                if isinstance(result_error, dict):
                    error_message = str(
                        result_error.get("message") or result_error.get("code") or result_error
                    )
                else:
                    error_message = str(result_error)
            elif reason is TurnEndReason.BLOCKED:
                status = "blocked"
            elif reason is TurnEndReason.COMPLETED:
                status = "completed"
            else:
                status = "error"
                error_message = error_message or f"turn ended: {reason}"
        if error_message:
            error_message = error_message[:500]
        # 完成协议：答复末尾的收尾块（===WORKER_REPORT=== … ===END===）交给编排层结算，
        # 聊天记录/群聊日志只落去掉收尾块后的可见文本；解析失败（无块/格式坏）不算完成。
        # 无收尾块时再看提问块（===WORKER_QUESTION=== … ===END===）：登记提问并挂起派发。
        visible_text, report = split_worker_report(text)
        question_block: WorkerQuestion | None = None
        if report is None:
            visible_text, question_block = split_worker_question(visible_text)
        # 并行派发时多个参与者会同时收尾：群聊日志只有一份，追加 + 落盘须串行。
        group_write_lock = write_lock if write_lock is not None else asyncio.Lock()
        async with group_write_lock:
            if visible_text.strip():
                usage = getattr(result, "usage", None)
                usage_ok = usage is not None and getattr(usage, "total", lambda: 0)() > 0
                log.assistant_message(
                    AssistantMessage(content=[TextBlock(text=visible_text)]),
                    usage=usage if usage_ok else None,
                    extra={"sender": pid, "sender_name": pname, "kind": "chat"},
                )
            turn_data: dict[str, Any] = {
                "dispatch_id": dispatch_id,
                "participant": pid,
                "participant_name": pname,
                "mode": mode,
                "status": status,
                "output_session": str(sub.session_id),
                "error": error_message,
                "created_at": started_at,
                "finished_at": rt.clock.now().isoformat(),
            }
            if active_task is not None:
                turn_data["task_id"] = active_task["task_id"]
            log.group_turn(turn_data)
            meter.record(session_id, log)
            await log.flush(durable=True)
        # 提问与结算：回合正常收尾且带提问块 → 登记提问（派发转 waiting、通知协调者），
        # 不结算，等答复后由监督器唤醒续跑同一 worker；经 CLI 提问（已登记 pending）后
        # 本轮结束也保持 waiting。其余情况按收尾块/回合结局结算（幂等防迟到，安全重入）。
        asked_question: dict[str, Any] | None = None
        if orch_dispatch_id is not None:
            try:
                if report is None and question_block is not None and status == "completed":
                    asked_question = state.orchestration.ask_question(
                        orch_dispatch_id,
                        question_block.question,
                        options=question_block.options,
                        asked_by=pid,
                    )
                hold_waiting = asked_question is not None
                if asked_question is None:
                    current = state.orchestration.get_dispatch(orch_dispatch_id)
                    latest = state.orchestration.latest_question_for_dispatch(orch_dispatch_id)
                    if (
                        current is not None
                        and current["status"] == "waiting"
                        and latest is not None
                        and latest["status"] == "pending"
                    ):
                        # 本轮已通过通道登记提问、尚未答复：保持 waiting 等答复唤醒。
                        hold_waiting = True
                        asked_question = latest
                if not hold_waiting:
                    state.orchestration.settle_dispatch(
                        orch_dispatch_id,
                        report=report,
                        turn_status=status,
                        error=error_message,
                        output_session=str(sub.session_id),
                        write_task=write_task,
                        usage=_orchestration_usage(result),
                    )
            except Exception:  # pragma: no cover - 编排库异常不丢弃已落盘的群聊回合
                _LOGGER.exception("orchestration settle failed: %s", orch_dispatch_id)
        return {
            "participant": pid,
            "sender_name": pname,
            "mode": mode,
            "status": status,
            "text": visible_text,
            "report": (
                None
                if report is None
                else {
                    "outcome": report.outcome,
                    "summary": report.summary,
                    "files": list(report.files),
                }
            ),
            "question": asked_question,
            "output_session": str(sub.session_id),
            "error": error_message,
        }

    async def _group_dispatch(
        rt: Runtime,
        session_id: str,
        log: Any,
        *,
        prompt: str,
        targets: Sequence[str] | None,
        routing: str | None,
        mode: str | None,
        emit: Callable[[str, Any], Awaitable[None]],
        task_bindings: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """一次群聊派发（调用方已持有会话 turn 锁且拥有 log 唯一写入权）。"""
        _require_group_log(log)
        # 执行根是全局单例，会被其他会话或设置切换改变。群聊派发不像常驻对话那样
        # 经过 `_resident` 绑定工作区，若不先对齐，只读参与者（内置阿墨）会因
        # 「workdir != 当前执行根」报 WORKSPACE_MISMATCH。先按本群聊 cwd 绑定执行根。
        try:
            switched = rt.ensure_session_workspace(
                session_id,
                log.meta,
                rebind=True,
                blocker=lambda: _workspace_route_blocker(session_id),
            )
        except WorkspaceBindingError as exc:
            detail = dict(exc.details or {})
            code = detail.pop("code", "WORKSPACE_MISMATCH")
            raise GroupError(code, str(exc), status=409, details=detail) from exc
        if switched:
            _drop_idle_residents()
        effective_routing, resolved_targets = _group_plan(
            log.meta, log.events, prompt, targets=targets, routing=routing
        )
        tasks = agent_group.tasks_from_events(log.events)
        modes: dict[str, str] = {}
        write_tasks: dict[str, dict[str, Any]] = {}
        write_drifts: dict[str, dict[str, Any]] = {}
        for pid in resolved_targets:
            participant = agent_group.find_participant(log.meta.participants, pid)
            if participant is None:
                raise GroupError("UNKNOWN_PARTICIPANT", f"未知参与者：{pid}", status=400)
            effective_mode = _group_participant_mode(participant, tasks, mode)
            if effective_mode == "write":
                if agent_group.cli_agent_of(pid) is None:
                    raise GroupError(
                        "WRITE_NOT_SUPPORTED", "只有外部 CLI 参与者可以领取写任务", status=400
                    )
                claimed = agent_group.active_task_for_participant(
                    tasks, pid, statuses=frozenset({"claimed"})
                )
                if claimed is None:
                    raise GroupError(
                        "WRITE_TOKEN_REQUIRED", "该参与者没有写令牌：请先领取写任务", status=409
                    )
                # 基线漂移：主仓在领取任务后前进太多提交时拒绝派发（须在任何日志写入前判定）。
                source_repo = str(claimed.get("source_workspace") or "")
                drift = await asyncio.to_thread(
                    git_base_drift, Path(source_repo), str(claimed.get("base_commit") or "")
                )
                drift_limit = _group_base_drift_limit()
                if int(drift.get("behind") or 0) > drift_limit:
                    raise GroupError(
                        "BASE_DRIFT",
                        (
                            f"主仓在领取任务后已前进 {drift['behind']} 个提交，超过上限 {drift_limit}；"
                            "请清理后重新领取任务（或先合入最新基线）再派发"
                        ),
                        status=409,
                        details={
                            "task_id": str(claimed.get("task_id") or ""),
                            "behind": int(drift["behind"]),
                            "limit": drift_limit,
                            "commits": list(drift.get("commits") or []),
                            "base_commit": str(claimed.get("base_commit") or ""),
                            "head": str(drift.get("head") or ""),
                        },
                    )
                write_tasks[pid] = claimed
                write_drifts[pid] = drift
            modes[pid] = effective_mode
        dispatch_id = f"gd_{secrets.token_hex(6)}"
        log.user_message(prompt, extra={"sender": "user", "kind": "chat"})
        log.group_dispatch(
            {
                "dispatch_id": dispatch_id,
                "prompt": prompt[:2000],
                "targets": list(resolved_targets),
                "routing": effective_routing,
                "mode": mode or "auto",
                "created_at": rt.clock.now().isoformat(),
            }
        )
        await log.flush(durable=True)
        write_lock = asyncio.Lock()
        run_state: dict[str, Any] = {
            "dispatch_id": dispatch_id,
            "targets": list(resolved_targets),
            "runners": {},
            "worktrees": {},
            "log": log,
            "write_lock": write_lock,
        }
        meter.record(session_id, log)
        state.group_runs[session_id] = run_state
        results: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        orch_dispatch_ids: dict[str, str] = {}
        write_flags: dict[str, bool] = {}
        write_hints: dict[str, str] = {}
        try:
            # 预算名额按 targets 顺序预留：并行派发不能等别人跑完再数，否则会超支。
            paused = agent_group.group_paused(log.events)
            slots = agent_group.remaining_budget(log.meta, log.events)
            runnable: list[tuple[str, Participant]] = []
            for pid in resolved_targets:
                participant = agent_group.find_participant(log.meta.participants, pid)
                if participant is None:
                    continue
                pname = participant.name or agent_group.default_participant_name(pid)
                skip_reason: str | None = None
                if paused:
                    skip_reason = "paused"
                elif slots <= 0:
                    skip_reason = "budget"
                else:
                    slots -= 1
                if skip_reason is not None:
                    skipped.append({"participant": pid, "reason": skip_reason})
                    log.group_turn(
                        {
                            "dispatch_id": dispatch_id,
                            "participant": pid,
                            "participant_name": pname,
                            "mode": modes.get(pid, "readonly"),
                            "status": "skipped",
                            "reason": skip_reason,
                            "output_session": None,
                            "created_at": rt.clock.now().isoformat(),
                        }
                    )
                    continue
                runnable.append((pid, participant))
            if skipped:
                await log.flush()
            # P0 编排任务层：为本次实际执行的每个参与者建立 Task + Dispatch。
            # 写任务：沿用写任务 id 作为 Task id（同一 id 即同一 Task），worktree 记在
            # Dispatch 上；只读轮：每位参与者一个新 Task（spec=本次请求）。
            if runnable:
                orch_run = _orch_run(session_id, objective=prompt)
                bound = dict(task_bindings or {})
                for pid, participant in runnable:
                    effective_mode = modes.get(pid, "readonly")
                    is_write = effective_mode == "write"
                    write_flags[pid] = is_write
                    worktree: str | None = None
                    if is_write:
                        claimed = write_tasks.get(pid)
                        if claimed is None:
                            raise GroupError(
                                "WRITE_TOKEN_REQUIRED",
                                "该参与者没有写令牌：请先领取写任务",
                                status=409,
                            )
                        task_id = str(claimed["task_id"])
                        worktree = str(claimed.get("worktree") or "") or None
                        state.orchestration.ensure_claimed_task(
                            orch_run["id"],
                            task_id,
                            spec=str(claimed.get("title") or task_id),
                            title=str(claimed.get("title") or task_id),
                        )
                        hints: list[str] = []
                        drift = write_drifts.get(pid) or {}
                        behind = int(drift.get("behind") or 0)
                        if behind > 0:
                            commits_txt = "\n".join(
                                f"- {item}" for item in (drift.get("commits") or [])
                            )
                            hints.append(
                                f"【基线漂移提示】主仓在你领取任务后已新增 {behind} 个提交"
                                f"（当前 HEAD {str(drift.get('head') or '')[:12]}），"
                                f"你的工作树基线为 {str(claimed.get('base_commit') or '')[:12]}。"
                                "合并时若同一文件也被主仓改动会被判为冲突，请避免覆盖这些提交的改动。"
                                + (f"最近提交：\n{commits_txt}" if commits_txt else "")
                            )
                        orch_task = state.orchestration.get_task(task_id)
                        review_note = str((orch_task or {}).get("review_note") or "").strip()
                        if not review_note:
                            review_note = str(claimed.get("note") or "").strip()
                        if review_note:
                            hints.append(
                                f"【上轮评审意见】上一轮该任务的提交被驳回，评审意见：{review_note}\n"
                                "请先针对该意见修正，再重新提交并在 summary 中说明如何处理。"
                            )
                        if hints:
                            write_hints[pid] = "\n\n".join(hints)
                    elif pid in bound:
                        task_id = bound[pid]
                        bound_task = state.orchestration.get_task(task_id)
                        if bound_task is None or bound_task["run_id"] != orch_run["id"]:
                            raise OrchestrationError(
                                "TASK_NOT_FOUND",
                                f"任务不存在或不属于当前会话的编排运行：{task_id}",
                                status=404,
                            )
                    else:
                        pname = participant.name or agent_group.default_participant_name(pid)
                        created_task = state.orchestration.create_task(
                            orch_run["id"],
                            prompt,
                            title=f"{pname} · {prompt[:60]}",
                        )
                        task_id = str(created_task["id"])
                    dispatch = state.orchestration.start_dispatch(
                        orch_run["id"],
                        task_id,
                        session_id=session_id,
                        participant=pid,
                        mode=effective_mode,
                        worktree=worktree,
                    )
                    orch_dispatch_ids[pid] = str(dispatch["id"])
            # 真并行：所有可跑参与者同时下发（Codex 走常驻 app-server，其余走各自子进程）。
            parallel_tasks: list[asyncio.Task[dict[str, Any]]] = [
                asyncio.create_task(
                    _run_group_participant(
                        rt,
                        session_id,
                        log,
                        participant=participant,
                        prompt=prompt,
                        dispatch_id=dispatch_id,
                        routing=effective_routing,
                        mode=modes.get(pid, "readonly"),
                        emit=emit,
                        run_state=run_state,
                        write_lock=write_lock,
                        orch_dispatch_id=orch_dispatch_ids.get(pid),
                        write_task=write_flags.get(pid, False),
                        extra_prompt=write_hints.get(pid),
                    )
                )
                for pid, participant in runnable
            ]
            outcomes: list[Any] = []
            if parallel_tasks:
                outcomes = list(await asyncio.gather(*parallel_tasks, return_exceptions=True))
            for (pid, _participant), outcome in zip(runnable, outcomes, strict=True):
                if isinstance(outcome, GroupError):
                    skipped.append(
                        {"participant": pid, "reason": outcome.code, "message": outcome.message}
                    )
                    continue
                if isinstance(outcome, BaseException):
                    raise outcome
                results.append(outcome)
        finally:
            # 收尾兜底：参与者提前抛错或初始化中断时，已建的 Dispatch 不能留在 dispatched。
            for orch_id in orch_dispatch_ids.values():
                try:
                    current = state.orchestration.get_dispatch(orch_id)
                    if current is not None and current["status"] == "dispatched":
                        state.orchestration.settle_dispatch(
                            orch_id,
                            report=None,
                            turn_status="aborted",
                            error="派发未执行或参与者提前失败",
                        )
                except Exception:  # pragma: no cover - 编排库异常不影响群聊收尾
                    _LOGGER.exception("orchestration sweep failed: %s", orch_id)
            if state.group_runs.get(session_id) is run_state:
                state.group_runs.pop(session_id, None)
        await log.flush(durable=True)
        return {
            "dispatch_id": dispatch_id,
            "routing": effective_routing,
            "targets": list(resolved_targets),
            "results": results,
            "skipped": skipped,
        }

    def _external_card(agent_id: str) -> tuple[dict[str, Any], str]:
        """校验外部智能体可用于单聊，返回 `(卡片刻表, 可执行文件路径)`。

        凭据与权限由外部 CLI 自己管理：这里只确认它已安装、已启用且适配器已支持。
        """
        if not agent_adapters.is_chat_supported(agent_id):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "AGENT_NOT_CHAT_SUPPORTED",
                    "message": "该智能体暂不支持会话内单聊（当前支持：Claude Code、Codex）",
                },
            )
        try:
            view = AgentHubStore(state.settings.data_dir).view()
        except Exception as exc:  # pragma: no cover - 存储损坏/权限异常降级为不可用
            raise HTTPException(
                status_code=409,
                detail={"code": "AGENT_UNAVAILABLE", "message": f"读取智能体列表失败：{exc}"},
            ) from exc
        card = next(
            (item for item in view.get("items", []) if item.get("id") == agent_id),
            None,
        )
        if card is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "AGENT_NOT_FOUND", "message": f"未找到智能体：{agent_id}"},
            )
        if not card.get("available"):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "AGENT_UNAVAILABLE",
                    "message": f"智能体未安装或不可用：{card.get('name') or agent_id}",
                },
            )
        if not card.get("enabled"):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "AGENT_DISABLED",
                    "message": f"智能体已停用：{card.get('name') or agent_id}",
                },
            )
        executable = str(card.get("executable") or "")
        if not executable:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "AGENT_UNAVAILABLE",
                    "message": f"未找到可执行文件：{card.get('name') or agent_id}",
                },
            )
        return card, executable

    async def _run_external_session(
        rt: Runtime,
        session_id: str,
        log: SessionLog,
        text: str,
        *,
        emit: Callable[[str, Any], Awaitable[None]],
    ) -> TurnResult:
        """跑一轮外部智能体单聊（调用方已持有会话 turn 锁）。"""
        if session_id in state.residents:
            # 外部以磁盘重开的日志为写者，绝不能拿旧 probe 接管常驻对象的缓冲。
            raise error_status(409, "SESSION_BUSY", "内置智能体尚未交还日志，请稍后重试。")
        agent_id = log.meta.agent_id
        if not agent_id:  # pragma: no cover - 调用方只在已绑定时进入
            raise HTTPException(status_code=409, detail="会话未绑定外部智能体")
        _card, executable = _external_card(agent_id)
        handle = ExternalRunHandle(agent_id)
        state.runners[session_id] = handle
        try:
            workdir = _session_workspace(log, rt)
            return await run_external_turn(
                runtime=rt,
                log=log,
                agent_id=agent_id,
                executable=executable,
                prompt=text,
                emit=emit,
                handle=handle,
                workdir=workdir,
                approval_handler=_external_approval_handler(session_id, agent_id, workdir),
            )
        finally:
            if state.runners.get(session_id) is handle:
                state.runners.pop(session_id, None)

    async def _noop_emit(_name: str, _payload: Any) -> None:
        return None

    async def _resident(
        rt: Runtime,
        session_id: str,
        *,
        permission: PermissionMode | None = None,
        max_steps: int | None = None,
        bus: TypedEventBus | None = None,
        rebind: bool = True,
        background: bool = False,
        scheduled: TriggerRecord | None = None,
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

        def _assert_writer(log: SessionLog, agent: Agent | None = None) -> None:
            # 内置群聊输出是只读子会话，由独立的成员 Agent 持有日志。
            # 控制请求不能把活动写入者当作崩溃现场做半开修复。
            current = state.runners.get(session_id)
            if log.meta.readonly or (current is not None and current is not agent):
                raise HTTPException(409, detail="会话日志由其他执行者持有或只读")
            if scheduled and (
                not rt.scheduled_current(log, scheduled)
                or (agent and (agent.status is not AgentStatus.IDLE or not agent.inbox.empty()))
            ):
                raise HTTPException(409, detail="定时任务目标已被占用或绑定失效")

        def _assert_workspace(log: Any) -> None:
            """委托 Runtime 统一守卫：会话身份、忙占用、个人目录隔离与普通目录自动恢复。"""
            try:
                switched = rt.ensure_session_workspace(
                    session_id,
                    getattr(log, "meta", None),
                    rebind=rebind and scheduled is None,
                    blocker=lambda: _workspace_route_blocker(session_id),
                )
            except WorkspaceBindingError as exc:
                detail = dict(exc.details or {})
                code = detail.pop("code", "WORKSPACE_MISMATCH")
                raise HTTPException(status_code=409, detail={"code": code, **detail}) from exc
            if switched:
                _drop_idle_residents()

        cached = state.residents.get(session_id)
        if cached is not None and rebind and cached[0].has_unflushed:
            _assert_writer(*cached)
            # 先经原写者确认上次失败/中断的缓冲前缀；异常时拒绝重绑或派发。
            await cached[0].flush(durable=True)
            cached = state.residents.get(session_id)
        if cached is not None:
            _assert_writer(*cached)
            _assert_workspace(cached[0])
            cached = state.residents.get(session_id)
        if (
            cached is not None
            and session_id in state.stale
            and _resident_idle(session_id, cached[1])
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
                    scheduled=scheduled,
                )
            return log, agent
        # 建常驻 Agent 必须串行：两个并发请求（尤其 `/inject` 不持 turn 锁）会各自
        # 从旧 seq 造一份 log，于是事件流出现重复 seq，整个会话再也读不出来。
        async with state.create_lock(session_id):
            # 等到锁之后再查一次：前一个请求可能刚刚建好。
            again = state.residents.get(session_id)
            if again is not None:
                _assert_writer(*again)
                _assert_workspace(again[0])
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
                        scheduled=scheduled,
                    )
                return log, agent
            # 走到这里才叫"确认没有活动写入者"：本进程此刻既不持有这个会话的 Agent，
            # 也没有正在建的（创建被 create-lock 串起来）。只有此刻才允许修日志——
            # 修复是**追加事件**，在有活动写入者时做，等于给事件流塞重复 seq。
            pre = await _open(rt, session_id)
            _assert_writer(pre)
            if pre.meta.kind == "group":
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "GROUP_SESSION",
                        "message": "群聊会话不支持该操作，请通过群聊派发接口（/group/dispatch）发言",
                    },
                )
            if pre.meta.agent_id:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "EXTERNAL_AGENT_SESSION",
                        "message": "该会话已绑定外部智能体，请通过对话接口（/stream）发消息",
                    },
                )
            log = await _open(rt, session_id, recover=True)
            _assert_writer(log)
            _assert_workspace(log)
            agent = rt.agent(
                log,
                approver=state.broker,
                permission=permission,
                bus=bus,
                max_steps=max_steps,
                background=background,
                scheduled=scheduled,
            )
            state.residents[session_id] = (log, agent)
            # `protect=session_id`：刚建好的这一份不能被自己撑出来的容量挤掉。
            # 上限被占满且其余全都在跑时，它是唯一的 IDLE——不保护就会当场把
            # 自己 pop 掉，调用方拿着一个不在册的 Agent 启动 turn，下一个请求再建
            # 一份并走 repair，于是同一个会话出现两个写入者。
            _evict_residents(protect=session_id)
            return log, agent

    def _resident_idle(session_id: str, agent: Agent) -> bool:
        # 检查点 flush 和收尾仍持有日志写入权，虽未进入/已经退出 run_turn。
        cached = state.residents.get(session_id)
        return (
            cached is not None
            and cached[1] is agent
            and not cached[0].has_unflushed
            and session_id not in state.runners
            and agent.status is AgentStatus.IDLE
        )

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
                    if sid != protect and _resident_idle(sid, agent)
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
            if _resident_idle(session_id, agent):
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
            self._active: dict[str, Agent] = {}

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
                candidate = rt.unified_tasks.dispatch_for_session(session_id)
                log, agent = await _resident(
                    rt, session_id, permission=None, max_steps=None, bus=bus, background=True
                )
                if rt.unified_tasks.dispatch_for_session(session_id) is not candidate:
                    return False
                self._active[session_id] = agent
                app_state.runners[session_id] = agent
                try:
                    with app_state.broker.driver_round(session_id):
                        await body(log, agent, bus)
                finally:
                    if self._active.get(session_id) is agent:
                        del self._active[session_id]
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
            agent = self._active.get(session_id)
            if self._state.runners.get(session_id) is not agent or agent is None:
                return False
            agent.cancel(cause, reason=reason)
            if cause is CancelCause.DISPOSED:
                self._state.broker.stop_driver_waiters(session_id, agent.cancel_token)
            return True

    class _HeartbeatApiRunner:
        """心跳检查执行宿主：与用户消息、任务驱动共用同一把每会话锁和常驻 Agent。

        不新开执行通道：仍走 `_resident` 建的既有 Agent（工具执行器、Security 审批、
        记忆/上下文装配完全一致），以 `background=True` 套用无人值守执行守卫，并以
        可信内部来源（driver）落盘检查指令。首次检查创建任务主会话并回传 session_id，
        之后复用同一主会话（任务 ↔ 主会话一一对应）。
        """

        def __init__(self, app_state: AppState) -> None:
            self._state = app_state

        async def _deliver(
            self, session_id: str, request: HeartbeatCheckRequest
        ) -> HeartbeatRunResult:
            app_state = self._state
            rt = app_state.runtime
            if rt is None:
                return HeartbeatRunResult(
                    status="failed", session_id=session_id, detail="runtime_unavailable"
                )
            bus = TypedEventBus()
            log, agent = await _resident(
                rt,
                session_id,
                permission=None,
                max_steps=None,
                bus=bus,
                background=True,
            )
            app_state.runners[session_id] = agent
            try:
                agent.send(request.prompt, source=DRIVER_INBOX_SOURCE)
                result = await agent.run_turn()
            finally:
                if app_state.runners.get(session_id) is agent:
                    app_state.runners.pop(session_id, None)
                with contextlib.suppress(Exception):
                    await log.flush(durable=True)
            if result is None:
                return HeartbeatRunResult(
                    status="busy", session_id=session_id, detail="turn_not_started"
                )
            if result.error is not None and not result.text:
                return HeartbeatRunResult(
                    status="failed",
                    session_id=session_id,
                    tokens_input=result.usage.input_tokens,
                    tokens_output=result.usage.output_tokens,
                    steps=result.steps,
                    detail=f"turn_error: {result.error}",
                )
            return HeartbeatRunResult(
                status="completed",
                text=result.text or "",
                tokens_input=result.usage.input_tokens,
                tokens_output=result.usage.output_tokens,
                steps=result.steps,
                session_id=session_id,
            )

        async def run_check(self, request: HeartbeatCheckRequest) -> HeartbeatRunResult:
            app_state = self._state
            rt = app_state.runtime
            if rt is None:
                return HeartbeatRunResult(status="failed", detail="runtime_unavailable")
            session_id = request.session_id
            created = False
            try:
                if session_id is None:
                    log = await rt.new_session(title=f"心跳：{request.task_title}"[:80])
                    session_id = str(log.session_id)
                    created = True
                    # 模型执行前立刻绑定主会话：超时/取消时宿主无法返回结果，否则
                    # 任务侧仍为 session_id=None，下一次检查会再建第二个主会话。
                    if request.session_binder is not None:
                        try:
                            await request.session_binder(session_id)
                        except Exception:
                            _LOGGER.exception(
                                "heartbeat session binding failed (task=%s session=%s)",
                                request.task_id,
                                session_id,
                            )
                lock = app_state.lock(session_id)
                if lock.locked():
                    return HeartbeatRunResult(
                        status="busy",
                        session_id=session_id,
                        session_created=created,
                        detail="session_busy",
                    )
                async with lock:
                    result = await self._deliver(session_id, request)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return HeartbeatRunResult(
                    status="failed",
                    session_id=session_id,
                    session_created=created,
                    detail=f"{type(exc).__name__}: {exc}"[:500],
                )
            if created and result.status == "completed":
                result = result.model_copy(update={"session_created": True})
            if result.session_id is None:
                result = result.model_copy(update={"session_id": session_id})
            return result

        async def aclose(self) -> None:
            return None

    @api.post("/sessions/{session_id}/messages")
    async def send_message(session_id: str, payload: SendMessage) -> dict[str, Any]:
        rt = get_runtime()
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(status_code=409, detail="session is already running a turn")
        async with lock:
            # 用户实时请求在场：心跳交互探针据此让位（结束即移除，不把后台自己算进来）。
            state.interactive_sessions.add(session_id)
            try:
                probe_log = await _open(rt, session_id)
                if getattr(probe_log.meta, "readonly", False):
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "READONLY_SESSION",
                            "message": "这是群聊的只读输出子会话，不能直接续聊；请在所属群聊里 @ 成员发言",
                        },
                    )
                await prepare_attachments(rt, probe_log, payload)
                if probe_log.meta.kind == "group":
                    try:
                        return await _group_dispatch(
                            rt,
                            session_id,
                            probe_log,
                            prompt=payload.text,
                            targets=None,
                            routing=None,
                            mode=None,
                            emit=_noop_emit,
                        )
                    except GroupError as exc:
                        raise _group_http_error(exc) from exc
                if probe_log.meta.agent_id:
                    external_result = await _run_external_session(
                        rt, session_id, probe_log, payload.text, emit=_noop_emit
                    )
                    return external_result.model_dump(mode="json")
                log, agent = await _resident(
                    rt, session_id, permission=payload.permission, max_steps=payload.max_steps
                )
                command = commands.parse(payload.text)
                if command is not None:
                    # 非流式端点也认命令：脚本与 CLI 用它，不该只有界面能用。
                    return await _run_command(log, command)
                inject, images = await prepare_attachments(rt, log, payload)
                # A01：程序说明与用户原话**分开传递**，不再拼接成一条——原话全程
                # 纯净（落盘/约束抽取/回查都只看原话），说明在出口渲染注入。
                state.runners[session_id] = agent
                try:
                    agent.send(payload.text, images=images, program_note=inject)
                    result = await agent.run_turn()
                finally:
                    state.runners.pop(session_id, None)
            finally:
                state.interactive_sessions.discard(session_id)
        if result is None:  # pragma: no cover - 输入非空必然有 turn
            raise HTTPException(status_code=500, detail="turn did not run")
        return result.model_dump(mode="json")

    def _log_detached_turn_error(fut: asyncio.Future[Any]) -> None:
        """SSE 断线后 turn 在后台收尾：异常记日志，不静默吞掉。"""
        if fut.cancelled():
            return
        exc = fut.exception()
        if exc is not None:
            _LOGGER.warning("detached turn failed after SSE disconnect: %s", exc)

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
        # 只读预检：外部智能体不可用时直接 4xx，不让 200 的 SSE 里才冒出错误提示。
        peek = await _open(rt, session_id)
        if getattr(peek.meta, "readonly", False):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "READONLY_SESSION",
                    "message": "这是群聊的只读输出子会话，不能直接续聊；请在所属群聊里 @ 成员发言",
                },
            )
        # 先返回明确的 4xx，不能等 SSE 200 后才报告附件失效。真正投递前再核验一次。
        await prepare_attachments(rt, peek, payload)
        if peek.meta.kind == "group":
            try:
                _group_plan(peek.meta, peek.events, payload.text, targets=None, routing=None)
            except GroupError as exc:
                raise _group_http_error(exc) from exc
        if peek.meta.agent_id:
            _external_card(peek.meta.agent_id)

        bus = TypedEventBus()
        active_log: dict[str, Any] = {}

        async def run_turn() -> Any:
            async with lock:
                state.interactive_sessions.add(session_id)
                try:
                    # 外部智能体会话：不建常驻内置 Agent，直接拉起外部 CLI 跑一轮。
                    # 日志只在锁内取（单写入者约束与内置路径一致）。
                    if session_id not in state.residents:
                        probe = await _open(rt, session_id)
                        if probe.meta.kind == "group":
                            active_log["log"] = probe
                            return await _group_dispatch(
                                rt,
                                session_id,
                                probe,
                                prompt=payload.text,
                                targets=None,
                                routing=None,
                                mode=None,
                                emit=bus.emit,
                            )
                        if probe.meta.agent_id:
                            active_log["log"] = probe
                            return await _run_external_session(
                                rt, session_id, probe, payload.text, emit=bus.emit
                            )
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
                    inject, images = await prepare_attachments(rt, log, payload)
                    # A01：与非流式端点同一纪律——原话与程序说明分开传递。
                    state.runners[session_id] = agent
                    try:
                        agent.send(payload.text, images=images, program_note=inject)
                        return await agent.run_turn()
                    finally:
                        state.runners.pop(session_id, None)
                finally:
                    state.interactive_sessions.discard(session_id)

        async def generator() -> AsyncIterator[bytes]:
            queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
            # 落盘控制事件（goal/change、todo/update、approval/*、task/* 等）不走 Runtime
            # 广播总线，只能在流内按 seq 增量补帧（白名单 + 脱敏）。
            cursor = after_seq

            def flush_control_frames() -> list[bytes]:
                nonlocal cursor
                cached = state.residents.get(session_id)
                log_obj = cached[0] if cached is not None else active_log.get("log")
                if log_obj is None:
                    return []
                events = log_obj.events
                frames: list[bytes] = []
                for event in list(events):
                    if event.seq <= cursor:
                        continue
                    name = str(event.type)
                    if name not in _SESSION_EVENT_FRAMES:
                        cursor = event.seq
                        continue
                    frames.append(sse_frame(name, sanitize_event_data(name, event.data)).encode())
                    cursor = event.seq
                return frames

            unsubscribers = [bus.on(name, _bus_forwarder(queue, name)) for name in _STREAM_EVENTS]
            task = asyncio.create_task(run_turn())
            try:
                # 先看"还有没有东西要发"，再看"对面还在不在"。
                # 顺序反过来的话，一个**很快**的请求（斜杠命令、命中缓存的回答）
                # 会在第一条帧入队之前就被断开检查判死：任务取消、队列作废、
                # 用户看到一个 200 的空响应，而他明明发了话。
                # P1-11：连接断开 ≠ 用户取消。turn 生命周期与 SSE 连接解耦：
                # 这里只停止向这条已断的连接推帧，让 run_turn 在后台继续跑完，
                # 事件照常落盘。用户刷新/切网后可用 after_seq 补洞续收；
                # 真正的"停止生成"走显式取消 API（agent.cancel），不走断线。
                async for chunk in sse_queue_stream(
                    request,
                    queue,
                    timeout_s=0.2,
                    on_tick=lambda: (flush_control_frames(), queue.empty() and task.done()),
                ):
                    yield chunk
                # 收尾：把本轮末尾刚写入的控制事件补完（例如 turn-end 前的 goal/change）。
                with contextlib.suppress(BaseException):
                    await task
                # 任务抛异常时以前是静默的：帧队列空、状态码 200、用户看到一条空回复，
                # 而屏幕上连"失败了"都不会出现。宁可多一条提示帧，也不要让人对着空白猜。
                if not task.cancelled() and (exc := task.exception()) is not None:
                    yield sse_frame(
                        "agent/notice", {"text": f"这一轮没跑起来：{exc}", "source": "error"}
                    ).encode()
            finally:
                for unsubscribe in unsubscribers:
                    unsubscribe()
                # P1-11：不因 SSE 连接结束而取消在途 turn。turn 是会话级事实，不是
                # 连接级副作用；断线后让它跑完并通过 session log 供重连补洞。
                # 仅当 generator 自身被外部强制关闭（如整个服务 shutdown）时才需要
                # 让 task 自然结束——这里不主动 cancel，避免误杀用户正在生成的回答。
                if not task.done():
                    task.add_done_callback(_log_detached_turn_error)

        return StreamingResponse(generator(), media_type="text/event-stream")

    @api.get("/sessions/{session_id}/status")
    async def session_status(session_id: str) -> dict[str, Any]:
        """这个会话现在在忙吗，以及 inbox 里还压着几条。

        没有它，外部（手机、语音、另一个会话）只能靠**撞一次 409** 才知道"它在跑"——
        那不是查询，是探测。`resident: false` 表示这个会话还没有常驻 Agent（从没跑过 turn），
        此时它必然空闲，但 inbox 也是空的。
        """
        group_run = state.group_runs.get(session_id)
        if group_run is not None:
            return {
                "resident": False,
                "status": str(AgentStatus.RUNNING),
                "pending_next_turn": 0,
                "pending_next_step": 0,
                "group": {
                    "dispatch_id": group_run.get("dispatch_id"),
                    "targets": list(group_run.get("targets") or []),
                    "active": sorted((group_run.get("runners") or {}).keys()),
                },
            }
        runner = state.runners.get(session_id)
        if isinstance(runner, ExternalRunHandle):
            return {
                "resident": False,
                "external_agent": runner.agent_id,
                "status": str(AgentStatus.RUNNING),
                "pending_next_turn": 0,
                "pending_next_step": 0,
            }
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
        if session_id in scheduled_writers:
            raise HTTPException(409, detail="定时任务执行中，请等待本轮结束或取消")
        if isinstance(state.runners.get(session_id), ExternalRunHandle):
            raise HTTPException(
                status_code=409, detail="外部智能体运行时不支持插话；请等待本轮结束或先取消"
            )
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
        if session_id in scheduled_writers:
            raise HTTPException(409, detail="定时任务执行中，不能混入其他输入")
        item = agent.inject(payload.text)
        return {
            "id": item.id,
            "kind": str(item.kind),
            "pending_next_step": agent.inbox.pending(InboxKind.NEXT_STEP),
        }

    def _approval_access(request: Request) -> None:
        if not state.broker.service.access_available:
            raise HTTPException(503, detail="授权存储状态待核实，请稍后重试")
        if not request.state.ua_live():
            raise HTTPException(403, detail="设备授权已失效")

    def _approval_scope(session_id: str, log: Any) -> set[str]:
        ids = {session_id}
        if log is not None and log.meta.kind == "group":
            ids.update(_group_approval_sessions(session_id, log))
        return ids

    def _approval_visible(request: Request, item: ApprovalRecord) -> bool:
        return objects.visible_refs(request, item.session_id, item.task_id) and (
            not item.schedule_trigger_id
            or bool(item.source_session_id and session_visible(request, item.source_session_id))
        )

    def _approval_product(request: Request, item: ApprovalRecord) -> dict[str, Any]:
        payload = dict(state.broker.product_payload(item))
        # 普通会话详情也会调用此投影；不借此把管理通道的目录快照带到非回环端。
        if (
            not request.client
            or not is_loopback_host(request.client.host)
            or (item.source_session_id and not session_visible(request, item.source_session_id))
        ):
            payload["execution_root"] = None
            payload["source_member"] = None
        return payload

    def _approval_payloads(request: Request, session_id: str, log: Any) -> list[dict[str, Any]]:
        _approval_access(request)
        require_session(request, session_id)
        scope = _approval_scope(session_id, log)
        visible = []
        for item in state.broker.pending():
            if item.session_id not in scope or not _approval_visible(request, item):
                continue
            payload = _approval_product(request, item)
            if item.session_id != session_id:
                payload["output_session"] = item.session_id
            visible.append(payload)
        return visible

    @api.get("/sessions/{session_id}/approvals", dependencies=_ADMIN)
    async def pending_approvals(
        session_id: str, request: Request, response: Response
    ) -> list[dict[str, Any]]:
        response.headers["Cache-Control"] = "no-store"
        log = None
        with contextlib.suppress(HTTPException):
            log = await _open(get_runtime(), session_id)
        return _approval_payloads(request, session_id, log)

    async def _decide_record(
        request: Request,
        approval_id: str,
        payload: ApprovalDecision,
        *,
        validate_scope: Callable[[ApprovalRecord], None] | None = None,
    ) -> JSONResponse:
        def validate(record: ApprovalRecord) -> None:
            _approval_access(request)
            objects.check_grant(request, record)
            if not _approval_visible(request, record):
                raise HTTPException(404, detail="授权对象不存在或未绑定")
            if record.schedule_trigger_id and (
                payload.version is None or not _scheduled_approval_valid(record)
            ):
                raise HTTPException(409, detail="定时审批已失效或缺少版本，请重新核对")
            if validate_scope is not None:
                validate_scope(record)

        _approval_access(request)
        record = state.broker.get(approval_id)
        if record is None:
            raise HTTPException(404, detail="授权对象不存在或未绑定")
        validate(record)
        try:
            resolved = await state.broker.resolve(
                approval_id,
                approved=payload.approved,
                actor="user",
                scope=payload.scope,
                note=payload.note,
                version=payload.version,
                validate=validate,
            )
        except (OSError, TaskManagementError):
            raise HTTPException(503, detail="审批可能已记录，请按审批编号重新核实") from None
        if not resolved:
            raise HTTPException(409, detail="approval is no longer valid")
        return JSONResponse({"resolved": True, "approval_id": approval_id})

    @api.post("/sessions/{session_id}/approvals/{call_id}", dependencies=_ADMIN)
    async def decide(
        session_id: str, call_id: str, payload: ApprovalDecision, request: Request
    ) -> JSONResponse:
        _approval_access(request)
        record = state.broker.get(call_id)
        if record is None and call_id.startswith("apr_"):
            raise HTTPException(status_code=404, detail="no pending approval with that id")
        # 主键和旧工具号不是互斥命名空间。即使父会话主键命中，也需查子会话工具号。
        try:
            log = await _open(get_runtime(), session_id)
        except HTTPException:
            raise HTTPException(404, detail="no pending approval with that id") from None

        def unique_target() -> ApprovalRecord:
            require_session(request, session_id)
            scope = _approval_scope(session_id, log)
            exact = state.broker.get(call_id)
            if exact is not None and (
                exact.session_id not in scope or not _approval_visible(request, exact)
            ):
                raise HTTPException(404, detail="no pending approval with that id")
            matches = {
                item.id: item
                for item in state.broker.pending()
                if item.tool_call_id == call_id
                and item.session_id in scope
                and _approval_visible(request, item)
            }
            # 已决主键也不允许降级成同名工具号，保留原主键的 409 语义。
            if exact is not None:
                matches[exact.id] = exact
            if not matches:
                raise HTTPException(404, detail="no pending approval with that id")
            if len(matches) != 1 or (
                exact is None and state.broker.service.scheduled_call_seen(scope, call_id)
            ):
                raise HTTPException(409, detail="审批调用号重复，请按审批编号处理")
            return cast(ApprovalRecord, next(iter(matches.values())))

        def validate_scope(item: ApprovalRecord) -> None:
            if unique_target().id != item.id:
                raise HTTPException(409, detail="审批已变化，请重新核对")

        target = unique_target()
        return await _decide_record(request, target.id, payload, validate_scope=validate_scope)

    # —— 群聊（Agent Hub M2/M3）：派发、暂停、中断与写任务 ——

    @api.post("/sessions/{session_id}/group/dispatch", dependencies=_ADMIN_WITH_ORIGIN)
    async def group_dispatch_route(
        session_id: str, payload: GroupDispatchRequest
    ) -> dict[str, Any]:
        """把一句话按路由派发给一个或多个参与者（默认只读）。"""
        rt = get_runtime()
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(
                status_code=409,
                detail={"code": "GROUP_BUSY", "message": "群聊正在派发或执行中，请稍后再试"},
            )
        async with lock:
            log = await _open(rt, session_id)
            try:
                result = await _group_dispatch(
                    rt,
                    session_id,
                    log,
                    prompt=payload.prompt,
                    targets=payload.targets or None,
                    routing=payload.routing,
                    mode=payload.mode,
                    emit=_noop_emit,
                )
            except GroupError as exc:
                raise _group_http_error(exc) from exc
            result["group"] = agent_group.group_state(log.meta, log.events)
            return result

    @api.post("/sessions/{session_id}/group/pause-all", dependencies=_ADMIN_WITH_ORIGIN)
    async def group_pause_all(session_id: str, payload: GroupPauseRequest) -> dict[str, Any]:
        """全体暂停/恢复：暂停时中断全部在途参与者，之后不再发起新调用。"""
        rt = get_runtime()
        run_state = state.group_runs.get(session_id)
        if run_state is not None:
            # 派发进行中：必须写同一份内存 log，避免两个对象各写各的 seq。
            log = run_state["log"]
            interrupted = sorted((run_state.get("runners") or {}).keys())
            if payload.paused:
                for handle in list((run_state.get("runners") or {}).values()):
                    with contextlib.suppress(Exception):
                        handle.cancel(CancelCause.USER, reason="group paused")
            log.group_paused(paused=payload.paused, by="user")
            await log.flush(durable=True)
            return {
                "paused": payload.paused,
                "interrupted": interrupted,
                "group": agent_group.group_state(log.meta, log.events),
            }
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(
                status_code=409,
                detail={"code": "GROUP_BUSY", "message": "群聊正在执行中，请稍后再试"},
            )
        async with lock:
            log = await _open(rt, session_id)
            _require_group_log(log)
            log.group_paused(paused=payload.paused, by="user")
            await log.flush(durable=True)
            return {
                "paused": payload.paused,
                "interrupted": [],
                "group": agent_group.group_state(log.meta, log.events),
            }

    @api.post(
        "/sessions/{session_id}/participants/{participant_id}/interrupt",
        dependencies=_ADMIN_WITH_ORIGIN,
    )
    async def group_interrupt_participant(session_id: str, participant_id: str) -> dict[str, Any]:
        """中断某位参与者当前在途的调用；不影响其他参与者。"""
        rt = get_runtime()
        await _open(rt, session_id)
        run_state = state.group_runs.get(session_id)
        handle = (run_state.get("runners") or {}).get(participant_id) if run_state else None
        if handle is None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "PARTICIPANT_IDLE",
                    "message": "该参与者当前没有在途调用",
                    "participant": participant_id,
                },
            )
        handle.cancel(CancelCause.USER, reason="user interrupt")
        return {"interrupted": True, "participant": participant_id}

    def _update_participant_write(
        log_obj: Any, participant_id: str, *, mode: str, worktree: str | None
    ) -> Any:
        updated = [
            item.model_copy(update={"mode": mode, "worktree": worktree})
            if item.agent_id == participant_id
            else item
            for item in log_obj.meta.participants
        ]
        return log_obj.meta.model_copy(update={"participants": updated})

    def _group_target_path(repo: Path, rel: str) -> Path:
        candidate = (repo / rel).resolve()
        if candidate == repo or not candidate.is_relative_to(repo):
            raise GroupError("INVALID_PATH", f"任务改动路径越界：{rel}", status=400)
        return candidate

    @api.post("/sessions/{session_id}/group/tasks/{task_id}/claim", dependencies=_ADMIN_WITH_ORIGIN)
    async def group_claim_task(
        session_id: str, task_id: str, payload: GroupTaskClaimRequest
    ) -> dict[str, Any]:
        """领取写任务：分配独立 Git worktree 与写令牌（仅外部 CLI 参与者）。"""
        rt = get_runtime()
        if not agent_group.TASK_ID_RE.match(task_id):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "INVALID_TASK_ID",
                    "message": "任务标识只能包含字母、数字、下划线与连字符（最长 48）",
                },
            )
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(
                status_code=409,
                detail={"code": "GROUP_BUSY", "message": "群聊正在执行中，请稍后再试"},
            )
        async with lock:
            log = await _open(rt, session_id)
            _require_group_log(log)
            try:
                pid = agent_group.resolve_participant_ref(
                    log.meta.participants, payload.participant
                )
                participant = agent_group.find_participant(log.meta.participants, pid)
                assert participant is not None
                if agent_group.cli_agent_of(pid) is None:
                    raise GroupError(
                        "WRITE_NOT_SUPPORTED",
                        "只有外部 CLI 参与者可以领取写任务（阿墨内置只读）",
                        status=400,
                    )
                tasks = agent_group.tasks_from_events(log.events)
                existing = agent_group.find_task(tasks, task_id)
                # 被驳回的任务允许重新领取（新一轮工作，会分配新 worktree 并保留上轮意见）；
                # 其余已存在的任务（进行中/已合并）仍拒绝重复领取。
                if existing is not None and existing.get("status") != "rejected":
                    raise GroupError("TASK_EXISTS", f"写任务已存在：{task_id}", status=409)
                if agent_group.active_task_for_participant(tasks, pid) is not None:
                    raise GroupError(
                        "TASK_ALREADY_ACTIVE",
                        "该参与者已有进行中的写任务，请先提交或拒绝",
                        status=409,
                    )
                repo = _group_repo_root(rt, log)
                wrapper = (
                    rt.settings.data_dir / "worktrees" / "group-tasks" / f"{session_id}-{task_id}"
                )
                if wrapper.exists():
                    wrapper = wrapper.with_name(f"{wrapper.name}-{secrets.token_hex(3)}")
                target = wrapper / (repo.name or "repo")
                branch = f"ua-group/{task_id}-{secrets.token_hex(3)}"
                try:
                    base_commit = await asyncio.to_thread(
                        create_git_worktree, repo, target, branch, ""
                    )
                except GitWorktreeError as exc:
                    raise GroupError(
                        "WORKTREE_CREATE_FAILED", f"创建 Git worktree 失败：{exc}", status=409
                    ) from exc
                # `.worktreeinclude`：把主仓里被 gitignore 的共享本地文件（.env 等）带进新工作树。
                try:
                    included = await asyncio.to_thread(apply_worktree_includes, repo, target)
                except GitWorktreeError as exc:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(
                            remove_git_worktree, repo, target, delete_branch=branch
                        )
                    raise GroupError(
                        "WORKTREE_INCLUDE_FAILED",
                        f"复制 .worktreeinclude 文件失败：{exc}",
                        status=409,
                    ) from exc
                # 重新领取被驳回的任务：顺手清理上一轮的旧工作树（保留其分支供审计）。
                if existing is not None:
                    old_worktree = str(existing.get("worktree") or "")
                    if old_worktree and old_worktree != str(target):
                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(remove_git_worktree, repo, Path(old_worktree))
                pname = participant.name or agent_group.default_participant_name(pid)
                now = rt.clock.now().isoformat()
                new_meta = _update_participant_write(log, pid, mode="write", worktree=str(target))
                await rt.store.update_meta(new_meta)
                log.set_meta(new_meta)
                log.group_task(
                    {
                        "operation": "claim",
                        "task_id": task_id,
                        "participant": pid,
                        "participant_name": pname,
                        "title": (payload.title or "").strip() or task_id,
                        "worktree": str(target),
                        "branch": branch,
                        "base_commit": base_commit,
                        "source_workspace": str(repo),
                        "included": included,
                        "created_at": now,
                    }
                )
                await log.flush(durable=True)
                # 统一映射（P0）：写任务领取即编排 Task 就绪（同一 task_id 即同一 Task），
                # 后续写回合的 Dispatch 携带 worktree；映射失败不阻断领取（派发时自愈）。
                try:
                    orch_run = _orch_run(
                        session_id, objective=(payload.title or "").strip() or task_id
                    )
                    state.orchestration.ensure_claimed_task(
                        orch_run["id"],
                        task_id,
                        spec=(payload.title or "").strip() or task_id,
                        title=(payload.title or "").strip() or task_id,
                    )
                except Exception:  # pragma: no cover - 编排库异常不阻断写任务领取
                    _LOGGER.exception("orchestration claim mapping failed: %s", task_id)
                tasks = agent_group.tasks_from_events(log.events)
                return {
                    "ok": True,
                    "task": agent_group.find_task(tasks, task_id),
                    "group": agent_group.group_state(new_meta, log.events),
                }
            except GroupError as exc:
                raise _group_http_error(exc) from exc

    @api.post(
        "/sessions/{session_id}/group/tasks/{task_id}/submit", dependencies=_ADMIN_WITH_ORIGIN
    )
    async def group_submit_task(
        session_id: str, task_id: str, payload: GroupTaskSubmitRequest
    ) -> dict[str, Any]:
        """提交写任务：冻结 worktree 改动并生成待审 diff。"""
        rt = get_runtime()
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(
                status_code=409,
                detail={"code": "GROUP_BUSY", "message": "群聊正在执行中，请稍后再试"},
            )
        async with lock:
            log = await _open(rt, session_id)
            _require_group_log(log)
            try:
                task = agent_group.find_task(agent_group.tasks_from_events(log.events), task_id)
                if task is None:
                    raise GroupError("TASK_NOT_FOUND", f"未知写任务：{task_id}", status=404)
                if task.get("status") != "claimed":
                    raise GroupError(
                        "TASK_NOT_CLAIMED", "只有已领取（未提交）的任务可以提交", status=409
                    )
                worktree = Path(str(task.get("worktree") or ""))
                if not worktree.is_dir():  # noqa: ASYNC240
                    raise GroupError(
                        "WORKTREE_MISSING", "写任务的 worktree 不存在或已归档", status=409
                    )
                base = str(task.get("base_commit") or "")
                try:
                    await asyncio.to_thread(git_stage_all, worktree)
                    diff, truncated = await asyncio.to_thread(git_staged_diff, worktree, base)
                    changes = await asyncio.to_thread(git_worktree_changes, worktree, base)
                except GitWorktreeError as exc:
                    raise GroupError(
                        "GIT_FAILED", f"读取 worktree 改动失败：{exc}", status=409
                    ) from exc
                files = sorted(
                    set(changes["added"]) | set(changes["modified"]) | set(changes["deleted"])
                )
                log.group_task(
                    {
                        "operation": "submit",
                        "task_id": task_id,
                        "summary": payload.summary.strip(),
                        "files": files,
                        "diff": diff,
                        "diff_truncated": truncated,
                        "created_at": rt.clock.now().isoformat(),
                    }
                )
                await log.flush(durable=True)
                tasks = agent_group.tasks_from_events(log.events)
                return {
                    "ok": True,
                    "task": agent_group.find_task(tasks, task_id),
                    "group": agent_group.group_state(log.meta, log.events),
                }
            except GroupError as exc:
                raise _group_http_error(exc) from exc

    @api.post("/sessions/{session_id}/group/tasks/{task_id}/merge", dependencies=_ADMIN_WITH_ORIGIN)
    async def group_merge_task(
        session_id: str,
        task_id: str,
        request: Request,
        payload: GroupTaskDecisionRequest | None = None,
    ) -> dict[str, Any]:
        """合并写任务：按文件逐个经变更台账落入群聊工作区（可用既有撤销接口回滚）。"""
        _require_loopback_client(request)
        rt = get_runtime()
        journal = _require_change_journal()
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(
                status_code=409,
                detail={"code": "GROUP_BUSY", "message": "群聊正在执行中，请稍后再试"},
            )
        note = payload.note.strip() if payload is not None and payload.note else None
        async with lock:
            log = await _open(rt, session_id)
            _require_group_log(log)
            try:
                task = agent_group.find_task(agent_group.tasks_from_events(log.events), task_id)
                if task is None:
                    raise GroupError("TASK_NOT_FOUND", f"未知写任务：{task_id}", status=404)
                if task.get("status") != "submitted":
                    raise GroupError(
                        "TASK_NOT_SUBMITTED", "只有已提交待审的任务可以合并", status=409
                    )
                repo = _group_repo_root(rt, log)
                source_ws = Path(str(task.get("source_workspace") or "")).resolve()  # noqa: ASYNC240
                if source_ws != repo:
                    raise GroupError(
                        "WORKSPACE_MISMATCH",
                        "写任务属于其他工作区，拒绝合并到当前工作区",
                        status=409,
                        details={
                            "task_workspace": str(source_ws),
                            "current_workspace": str(repo),
                        },
                    )
                worktree = Path(str(task.get("worktree") or ""))
                if not worktree.is_dir():  # noqa: ASYNC240
                    raise GroupError(
                        "WORKTREE_MISSING", "写任务的 worktree 不存在或已归档", status=409
                    )
                base = str(task.get("base_commit") or "")
                try:
                    changes = await asyncio.to_thread(git_worktree_changes, worktree, base)
                except GitWorktreeError as exc:
                    raise GroupError(
                        "GIT_FAILED", f"读取 worktree 改动失败：{exc}", status=409
                    ) from exc
                # 合并冲突预检：主仓在任务基线之后也改过同一文件时，直接落盘会覆盖他人改动。
                conflicts = await asyncio.to_thread(
                    git_merge_conflicts, repo, worktree, base, changes
                )
                conflict_policy = (
                    payload.conflict_policy
                    if payload is not None and payload.conflict_policy
                    else "abort"
                )
                if conflicts and conflict_policy != "overwrite":
                    raise GroupError(
                        "MERGE_CONFLICT",
                        f"主仓在任务基线之后也修改了 {len(conflicts)} 个文件，合并会覆盖这些改动；"
                        "确认覆盖请显式传 conflict_policy=overwrite",
                        status=409,
                        details={
                            "task_id": task_id,
                            "conflicts": conflicts,
                            "policy": conflict_policy,
                        },
                    )
                applied_changes: list[dict[str, Any]] = []
                change_ids: list[str] = []
                try:
                    for kind in ("added", "modified"):
                        for rel in changes[kind]:
                            source_file = worktree / rel
                            if not source_file.is_file():
                                continue
                            target_file = _group_target_path(repo, rel)
                            after = await asyncio.to_thread(source_file.read_bytes)
                            existed = target_file.is_file()
                            before = (
                                await asyncio.to_thread(target_file.read_bytes) if existed else None
                            )
                            record = journal.record_pending(
                                path=rel,
                                existed=existed,
                                before=before,
                                after=after,
                                sha_before=(
                                    hashlib.sha256(before).hexdigest()
                                    if before is not None
                                    else None
                                ),
                                sha_after=hashlib.sha256(after).hexdigest(),
                                tool="group_merge",
                                session_id=session_id,
                            )
                            applied = await apply_pending(
                                rt.execution.workspace, journal, record, session_id=session_id
                            )
                            change_ids.append(record.id)
                            applied_changes.append(
                                {
                                    "change_id": record.id,
                                    "path": rel,
                                    "action": kind,
                                    "status": applied.get("status"),
                                }
                            )
                    for rel in changes["deleted"]:
                        target_file = _group_target_path(repo, rel)
                        if not target_file.is_file():
                            continue
                        before = await asyncio.to_thread(target_file.read_bytes)
                        record = journal.record_intent(
                            path=rel,
                            existed=True,
                            before=before,
                            sha_before=hashlib.sha256(before).hexdigest(),
                            sha_after=None,
                            tool="group_merge",
                            session_id=session_id,
                            after_size=0,
                        )
                        try:
                            await asyncio.to_thread(target_file.unlink)
                        except OSError as exc:
                            journal.set_status(record.id, FAILED)
                            raise GroupError(
                                "MERGE_FAILED", f"删除 {rel} 失败：{exc}", status=409
                            ) from exc
                        journal.set_status(record.id, APPLIED)
                        change_ids.append(record.id)
                        applied_changes.append(
                            {
                                "change_id": record.id,
                                "path": rel,
                                "action": "deleted",
                                "status": APPLIED,
                            }
                        )
                except ChangeError as exc:
                    raise _change_http_error(exc) from exc
                new_meta = _update_participant_write(
                    log, str(task.get("participant") or ""), mode="readonly", worktree=None
                )
                await rt.store.update_meta(new_meta)
                log.set_meta(new_meta)
                log.group_task(
                    {
                        "operation": "merge",
                        "task_id": task_id,
                        "change_ids": change_ids,
                        "note": note,
                        "created_at": rt.clock.now().isoformat(),
                    }
                )
                await log.flush(durable=True)
                # 评审结论（P0）：合并 = Task 完成（解锁依赖并刷新 Run 汇总）。
                try:
                    state.orchestration.record_review(task_id, approved=True, note=note)
                except Exception:  # pragma: no cover - 编排库异常不阻断合并落盘
                    _LOGGER.exception("orchestration review failed: %s", task_id)
                tasks = agent_group.tasks_from_events(log.events)
                return {
                    "ok": True,
                    "task": agent_group.find_task(tasks, task_id),
                    "changes": applied_changes,
                    "conflicts": conflicts,
                    "group": agent_group.group_state(new_meta, log.events),
                }
            except GroupError as exc:
                raise _group_http_error(exc) from exc

    @api.post(
        "/sessions/{session_id}/group/tasks/{task_id}/reject", dependencies=_ADMIN_WITH_ORIGIN
    )
    async def group_reject_task(
        session_id: str,
        task_id: str,
        payload: GroupTaskDecisionRequest | None = None,
    ) -> dict[str, Any]:
        """拒绝写任务：不落盘、回收该参与者的写令牌（worktree 目录保留供审计）。"""
        rt = get_runtime()
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(
                status_code=409,
                detail={"code": "GROUP_BUSY", "message": "群聊正在执行中，请稍后再试"},
            )
        note = payload.note.strip() if payload is not None and payload.note else None
        async with lock:
            log = await _open(rt, session_id)
            _require_group_log(log)
            try:
                task = agent_group.find_task(agent_group.tasks_from_events(log.events), task_id)
                if task is None:
                    raise GroupError("TASK_NOT_FOUND", f"未知写任务：{task_id}", status=404)
                if task.get("status") not in agent_group.TASK_OPEN_STATUSES:
                    raise GroupError("TASK_CLOSED", "该写任务已结束，无法拒绝", status=409)
                new_meta = _update_participant_write(
                    log, str(task.get("participant") or ""), mode="readonly", worktree=None
                )
                await rt.store.update_meta(new_meta)
                log.set_meta(new_meta)
                log.group_task(
                    {
                        "operation": "reject",
                        "task_id": task_id,
                        "note": note,
                        "created_at": rt.clock.now().isoformat(),
                    }
                )
                await log.flush(durable=True)
                # 评审结论（P0）：拒绝 = Task 失败（同一 id 可重新领取时被重置为 ready）。
                try:
                    state.orchestration.record_review(task_id, approved=False, note=note)
                except Exception:  # pragma: no cover - 编排库异常不阻断拒绝记录
                    _LOGGER.exception("orchestration review failed: %s", task_id)
                tasks = agent_group.tasks_from_events(log.events)
                return {
                    "ok": True,
                    "task": agent_group.find_task(tasks, task_id),
                    "group": agent_group.group_state(new_meta, log.events),
                }
            except GroupError as exc:
                raise _group_http_error(exc) from exc

    @api.post("/sessions/{session_id}/group/tasks/cleanup", dependencies=_ADMIN_WITH_ORIGIN)
    async def group_cleanup_tasks(
        session_id: str, payload: GroupTaskCleanupRequest | None = None
    ) -> dict[str, Any]:
        """清理已终结（merged/rejected）写任务的 Git worktree：只删有退出证据的任务，分支保留。"""
        rt = get_runtime()
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(
                status_code=409,
                detail={"code": "GROUP_BUSY", "message": "群聊正在执行中，请稍后再试"},
            )
        async with lock:
            log = await _open(rt, session_id)
            _require_group_log(log)
            try:
                tasks = agent_group.tasks_from_events(log.events)
                wanted = (
                    payload.task_id.strip()
                    if payload is not None and payload.task_id and payload.task_id.strip()
                    else None
                )
                if wanted is not None:
                    only = agent_group.find_task(tasks, wanted)
                    if only is None:
                        raise GroupError("TASK_NOT_FOUND", f"未知写任务：{wanted}", status=404)
                    if only.get("status") not in agent_group.TASK_CLOSED_STATUSES:
                        raise GroupError(
                            "TASK_NOT_CLOSED",
                            "只有已合并或已拒绝的任务可以清理 worktree",
                            status=409,
                        )
                    candidates: list[dict[str, Any]] = [only]
                else:
                    candidates = list(tasks)
                cleaned: list[dict[str, Any]] = []
                skipped: list[dict[str, Any]] = []
                for task in candidates:
                    tid = str(task.get("task_id") or "")
                    if task.get("status") not in agent_group.TASK_CLOSED_STATUSES:
                        skipped.append({"task_id": tid, "reason": "not_closed"})
                        continue
                    if task.get("cleaned"):
                        skipped.append({"task_id": tid, "reason": "already_cleaned"})
                        continue
                    worktree = str(task.get("worktree") or "")
                    if not worktree:
                        skipped.append({"task_id": tid, "reason": "no_worktree"})
                        continue
                    repo = Path(str(task.get("source_workspace") or ""))
                    path = Path(worktree)
                    existed = await asyncio.to_thread(path.exists)
                    try:
                        await asyncio.to_thread(remove_git_worktree, repo, path)
                    except GitWorktreeError as exc:
                        skipped.append(
                            {"task_id": tid, "reason": "remove_failed", "message": str(exc)}
                        )
                        continue
                    log.group_task(
                        {
                            "operation": "cleanup",
                            "task_id": tid,
                            "worktree": worktree,
                            "branch": str(task.get("branch") or ""),
                            "removed": existed,
                            "created_at": rt.clock.now().isoformat(),
                        }
                    )
                    cleaned.append(
                        {
                            "task_id": tid,
                            "worktree": worktree,
                            "branch": str(task.get("branch") or ""),
                            "removed": existed,
                        }
                    )
                if cleaned:
                    await log.flush(durable=True)
                return {
                    "ok": True,
                    "cleaned": cleaned,
                    "skipped": skipped,
                    "group": agent_group.group_state(log.meta, log.events),
                }
            except GroupError as exc:
                raise _group_http_error(exc) from exc

    # —— 多智能体编排（P0 任务层）：Run / Task / Dispatch / Gate / Message ——

    # —— P1 监督器：就绪的带 assignee 任务自动派发（全局并发上限 + 退避重试） ——
    # 定义在路由段内是为了复用 `_group_dispatch`/`_open`/`_noop_emit`；lifespan 在
    # create_app 返回之后才运行，届时这些闭包已全部绑定。
    supervisor_tasks: set[asyncio.Task[Any]] = set()
    supervisor_claims: set[str] = set()
    resume_claims: set[str] = set()

    async def _resume_orch_dispatch(session_id: str, dispatch_id: str) -> None:
        """唤醒等待答复的派发：把最新答复注入同一 worker 的续跑回合（同派发/同任务）。

        续跑沿用原 Dispatch 与参与者子会话（Codex 同线程 / Claude 走 --resume），
        结束时按原协议收尾结算（`settle_dispatch` 接受 `waiting`）；再次提问则继续
        等待下一轮答复。群聊被占用时直接返回，由监督器下一轮重试。
        """
        try:
            dispatch = state.orchestration.get_dispatch(dispatch_id)
            if dispatch is None or dispatch["status"] != "waiting":
                return
            if dispatch_id in state.orch_runners:
                return  # worker 回合/进程仍在跑（CLI 提问等待中），它自己会取到答复继续
            question = state.orchestration.latest_question_for_dispatch(dispatch_id)
            if question is None or question["status"] != "answered":
                return
            rt = get_runtime()
            lock = state.lock(session_id)
            if lock.locked():
                return
            async with lock:
                dispatch = state.orchestration.get_dispatch(dispatch_id)
                if dispatch is None or dispatch["status"] != "waiting":
                    return
                if dispatch_id in state.orch_runners:
                    return
                question = state.orchestration.latest_question_for_dispatch(dispatch_id)
                if question is None or question["status"] != "answered":
                    return
                log = await _open(rt, session_id)
                _require_group_log(log)
                participant = agent_group.find_participant(
                    log.meta.participants, str(dispatch["participant"])
                )
                if participant is None:
                    state.orchestration.settle_dispatch(
                        dispatch_id,
                        report=None,
                        turn_status="aborted",
                        error="参与者已不在群聊中，无法唤醒继续",
                    )
                    return
                pname = participant.name or agent_group.default_participant_name(
                    participant.agent_id
                )
                task = state.orchestration.get_task(str(dispatch["task_id"]))
                prompt = str((task or {}).get("spec") or "")
                answer_text = str(question.get("answer") or "")
                responder = str(question.get("answered_by") or "协调者")
                extra_prompt = (
                    "【提问已获答复】你此前提出的问题："
                    f"{question['question']}\n"
                    f"{responder} 的答复：{answer_text}\n"
                    "请基于该答复继续完成原任务；结束时在最终答复末尾提交收尾块"
                    "（===WORKER_REPORT=== … ===END===）；若仍有疑问可再次提交提问块。"
                )
                # 等待期间发给该派发的消息随答复一并投递（标记已读；答复邮件本身不再重复列）。
                reader_id = f"dispatch:{dispatch_id}"
                delivered: list[dict[str, Any]] = []
                try:
                    delivered = state.orchestration.inbox(
                        str(dispatch["run_id"]),
                        reader_id,
                        participant=str(dispatch["participant"]),
                        dispatch_id=dispatch_id,
                        mark_read=False,
                    )
                except Exception:  # pragma: no cover - 收件箱读取失败不影响唤醒
                    _LOGGER.exception("resume inbox read failed: %s", dispatch_id)
                    delivered = []
                pending_messages = [
                    item
                    for item in delivered
                    if item.get("type") != "dispatch"
                    and not (
                        isinstance(item.get("payload"), dict)
                        and str(item["payload"].get("question_id") or "") == str(question["id"])
                    )
                ]
                for item in delivered:
                    try:
                        state.orchestration.mark_message_read(str(item["id"]), reader_id)
                    except Exception:  # pragma: no cover - 回执失败不影响唤醒
                        _LOGGER.debug("resume mark read failed: %s", item.get("id"))
                if pending_messages:
                    extra_prompt += "\n\n【等待期间收到的消息】请一并处理：\n" + "\n".join(
                        f"- [{item['type']}] 来自 {item['from']}：{item['subject']}"
                        + (f"\n  {item['body']}" if item.get("body") else "")
                        for item in pending_messages
                    )
                mode = str(dispatch.get("mode") or "readonly")
                log.user_message(
                    f"（答复 {pname} 的提问）{answer_text}",
                    extra={"sender": "user", "kind": "chat"},
                )
                if pending_messages:
                    log.user_message(
                        f"（给 {pname} 的消息）"
                        + "；".join(
                            f"{item['subject']}：{item['body']}"
                            if item.get("body")
                            else str(item["subject"])
                            for item in pending_messages
                        ),
                        extra={"sender": "user", "kind": "chat"},
                    )
                await log.flush(durable=True)
                run_state: dict[str, Any] = {
                    "dispatch_id": dispatch_id,
                    "targets": [participant.agent_id],
                    "runners": {},
                    "log": log,
                    "write_lock": asyncio.Lock(),
                    "resumed": True,
                }
                state.group_runs[session_id] = run_state
                try:
                    await _run_group_participant(
                        rt,
                        session_id,
                        log,
                        participant=participant,
                        prompt=prompt,
                        dispatch_id=dispatch_id,
                        routing="mention",
                        mode=mode,
                        emit=_noop_emit,
                        run_state=run_state,
                        write_lock=run_state["write_lock"],
                        orch_dispatch_id=dispatch_id,
                        write_task=mode == "write",
                        extra_prompt=extra_prompt,
                    )
                except Exception as exc:
                    _LOGGER.exception("resume dispatch failed: %s", dispatch_id)
                    current = state.orchestration.get_dispatch(dispatch_id)
                    latest = state.orchestration.latest_question_for_dispatch(dispatch_id)
                    if (
                        current is not None
                        and current["status"] == "waiting"
                        and (latest is None or latest["status"] == "answered")
                    ):
                        state.orchestration.settle_dispatch(
                            dispatch_id,
                            report=None,
                            turn_status="aborted",
                            error=f"唤醒失败：{type(exc).__name__}: {exc}",
                        )
                finally:
                    if state.group_runs.get(session_id) is run_state:
                        state.group_runs.pop(session_id, None)
                    try:
                        await log.flush(durable=True)
                    except asyncio.CancelledError:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - 唤醒异常不能拖垮后台任务
            _LOGGER.exception("resume dispatch failed: %s", dispatch_id)
        finally:
            resume_claims.discard(dispatch_id)

    def _schedule_resume(session_id: str, dispatch_id: str) -> bool:
        """答复/消息到达后立即安排唤醒（去重）；群聊占用时交由监督器下一轮重试。"""
        if dispatch_id in resume_claims or dispatch_id in state.orch_runners:
            return False
        if not session_id or state.lock(session_id).locked():
            return False
        dispatch = state.orchestration.get_dispatch(dispatch_id)
        if dispatch is None or dispatch["status"] != "waiting":
            return False
        resume_claims.add(dispatch_id)
        job = asyncio.create_task(_resume_orch_dispatch(session_id, dispatch_id))
        supervisor_tasks.add(job)
        job.add_done_callback(supervisor_tasks.discard)
        return True

    async def _wake_waiting() -> None:
        """扫描已答复的等待派发并唤醒同一 worker 续跑（监督器每轮调用）。"""
        if state.runtime is None:
            return
        for dispatch in state.orchestration.resumable_dispatches():
            dispatch_id = str(dispatch["id"])
            if dispatch_id in resume_claims or dispatch_id in state.orch_runners:
                continue
            session_id = str(dispatch.get("session_id") or "")
            if not session_id or state.lock(session_id).locked():
                continue
            resume_claims.add(dispatch_id)
            job = asyncio.create_task(_resume_orch_dispatch(session_id, dispatch_id))
            supervisor_tasks.add(job)
            job.add_done_callback(supervisor_tasks.discard)

    async def _supervised_dispatch(session_id: str, task_id: str) -> None:
        try:
            rt = get_runtime()
            lock = state.lock(session_id)
            if lock.locked():
                return
            async with lock:
                task = state.orchestration.get_task(task_id)
                if task is None or task["status"] != "ready":
                    return
                assignee = str(task.get("assignee") or "").strip()
                if not assignee:
                    return
                log = await _open(rt, session_id)
                _require_group_log(log)
                try:
                    pid = agent_group.resolve_participant_ref(log.meta.participants, assignee)
                    await _group_dispatch(
                        rt,
                        session_id,
                        log,
                        prompt=str(task.get("spec") or ""),
                        targets=[pid],
                        routing=None,
                        mode="readonly",
                        emit=_noop_emit,
                        task_bindings={pid: task_id},
                    )
                except GroupError as exc:
                    _LOGGER.info("supervisor dispatch skipped (task=%s): %s", task_id, exc.message)
        except Exception:  # pragma: no cover - 监督器异常不能拖垮后台循环
            _LOGGER.exception("supervisor dispatch failed: %s", task_id)
        finally:
            supervisor_claims.discard(task_id)

    async def _watchdog_once() -> None:
        """看护扫描：超时 / 无心跳（stalled）/ 失联（lost）三类信号分别结算。

        超时与无心跳先落失败结算（幂等，回合迟到的结算会被忽略），再取消仍在跑的
        执行器让它尽快退出；失联针对"记录还在途、进程里已无执行器"的孤儿。
        """
        if state.runtime is None:
            return
        flagged = state.orchestration.watchdog_dispatches(
            timeout_s=_orch_dispatch_timeout(), stall_s=_orch_stall_seconds()
        )
        for dispatch in flagged:
            dispatch_id = str(dispatch["id"])
            timed_out = dispatch.get("liveness") == LIVENESS_TIMEOUT
            turn_status = "timeout" if timed_out else "stalled"
            message = (
                "派发执行超过看护时限，已判定失败"
                if timed_out
                else "派发长时间没有心跳（无进展信号），已判定失败"
            )
            try:
                state.orchestration.settle_dispatch(
                    dispatch_id, report=None, turn_status=turn_status, error=message
                )
            except Exception:  # pragma: no cover - 看护结算失败不终止扫描
                _LOGGER.exception("watchdog settle failed: %s", dispatch_id)
            handle = state.orch_runners.get(dispatch_id)
            if handle is not None:
                with contextlib.suppress(Exception):
                    handle.cancel(CancelCause.DISPOSED, reason=message)
        active = set(state.orch_runners)
        for dispatch in state.orchestration.orphan_dispatches(
            active_ids=active, grace_s=_orch_dead_grace()
        ):
            dispatch_id = str(dispatch["id"])
            if dispatch_id in active:
                continue
            try:
                state.orchestration.settle_dispatch(
                    dispatch_id,
                    report=None,
                    turn_status="lost",
                    error="派发已无活跃执行器（执行器退出或异常跳过收尾），按失联结算",
                )
            except Exception:  # pragma: no cover - 看护结算失败不终止扫描
                _LOGGER.exception("watchdog lost settle failed: %s", dispatch_id)

    async def _supervise_once() -> None:
        if state.runtime is None:
            return
        limit = _orch_concurrency()
        in_flight = state.orchestration.in_flight_count()
        if in_flight >= limit:
            return
        spawned = 0
        for task in state.orchestration.due_tasks():
            if in_flight + spawned >= limit:
                break
            task_id = str(task["id"])
            if task_id in supervisor_claims:
                continue
            session_id = str(task["session_id"])
            if state.lock(session_id).locked():
                continue
            supervisor_claims.add(task_id)
            spawned += 1
            job = asyncio.create_task(_supervised_dispatch(session_id, task_id))
            supervisor_tasks.add(job)
            job.add_done_callback(supervisor_tasks.discard)

    async def _supervisor_loop() -> None:
        while True:
            try:
                await _watchdog_once()
                await _supervise_once()
                await _wake_waiting()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - 单次扫描失败不终止监督器
                _LOGGER.exception("orchestration supervisor tick failed")
            await asyncio.sleep(_orch_supervisor_interval())

    async def _stop_supervisor(job: asyncio.Task[Any] | None) -> None:
        if job is not None:
            job.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await job
        pending = list(supervisor_tasks)
        for item in pending:
            item.cancel()
        if pending:
            with contextlib.suppress(Exception):
                await asyncio.gather(*pending, return_exceptions=True)
        supervisor_tasks.clear()
        supervisor_claims.clear()
        resume_claims.clear()

    def _orch_session_run(session_id: str) -> dict[str, Any]:
        run = state.orchestration.latest_run(session_id)
        if run is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "RUN_NOT_FOUND", "message": "该会话还没有编排运行（尚无派发）"},
            )
        return run

    def _orch_session_task(session_id: str, task_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        run = _orch_session_run(session_id)
        task = state.orchestration.get_task(task_id)
        if task is None or task["run_id"] != run["id"]:
            raise HTTPException(
                status_code=404,
                detail={"code": "TASK_NOT_FOUND", "message": f"未知任务：{task_id}"},
            )
        return run, task

    @api.get("/sessions/{session_id}/orchestration", dependencies=_ADMIN)
    async def get_orchestration(session_id: str) -> dict[str, Any]:
        """编排投影：Run / 任务（含各自 Dispatch）/ 门禁 / 最近邮件。"""
        rt = get_runtime()
        log = await _open(rt, session_id)
        _require_group_log(log)
        return _orchestration_view(session_id)

    @api.get("/sessions/{session_id}/orchestration/tasks/{task_id}/output", dependencies=_ADMIN)
    async def get_orchestration_task_output(session_id: str, task_id: str) -> dict[str, Any]:
        """任务输出回看：按派发列出 worker 输出子会话里的原始答复（只读，定长截断）。"""
        rt = get_runtime()
        log = await _open(rt, session_id)
        _require_group_log(log)
        run, task = _orch_session_task(session_id, task_id)
        dispatches = [
            item
            for item in state.orchestration.list_dispatches(run["id"])
            if item.get("task_id") == task_id
        ]
        outputs: list[dict[str, Any]] = []
        for item in dispatches:
            entry: dict[str, Any] = {
                "id": item.get("id"),
                "attempt": item.get("attempt"),
                "status": item.get("status"),
                "participant": item.get("participant"),
                "mode": item.get("mode"),
                "output_session": item.get("output_session"),
                "created_at": item.get("created_at"),
                "completed_at": item.get("completed_at"),
                "output": "",
                "output_truncated": False,
                "output_available": False,
            }
            sub_id = item.get("output_session")
            if isinstance(sub_id, str) and sub_id:
                sub_log: Any = None
                try:
                    sub_log = await _open(rt, sub_id)
                except HTTPException:
                    sub_log = None
                if sub_log is not None:
                    chunks: list[str] = []
                    for event in sub_log.events:
                        if event.type is not SessionEventType.ASSISTANT_MESSAGE:
                            continue
                        if event.data.get("kind") not in (None, "chat"):
                            continue
                        text = agent_group.group_message_text(event).strip()
                        if text:
                            chunks.append(text)
                    joined = "\n\n".join(chunks)
                    entry["output_available"] = True
                    if len(joined) > _ORCH_OUTPUT_TEXT_LIMIT:
                        joined = joined[:_ORCH_OUTPUT_TEXT_LIMIT] + "\n…（输出过长已截断）"
                        entry["output_truncated"] = True
                    entry["output"] = joined
            outputs.append(entry)
        return {"task_id": task_id, "run_id": run["id"], "task": task, "dispatches": outputs}

    @api.post("/sessions/{session_id}/orchestration/tasks", dependencies=_ADMIN_WITH_ORIGIN)
    async def create_orchestration_task(
        session_id: str, payload: OrchestrationTaskCreateRequest
    ) -> dict[str, Any]:
        """新建编排任务：无依赖为 ready，依赖未完成的 pending（依赖完成自动推进）。"""
        rt = get_runtime()
        log = await _open(rt, session_id)
        _require_group_log(log)
        assignee: str | None = None
        if payload.assignee and payload.assignee.strip():
            try:
                assignee = agent_group.resolve_participant_ref(
                    log.meta.participants, payload.assignee.strip()
                )
            except GroupError as exc:
                raise _group_http_error(exc) from exc
        run = _orch_run(session_id, objective=payload.spec)
        task = state.orchestration.create_task(
            run["id"],
            payload.spec,
            task_id=payload.task_id,
            title=payload.title,
            parent_id=payload.parent_id,
            deps=payload.deps,
            assignee=assignee,
        )
        return {"run": run, "task": task}

    @api.post(
        "/sessions/{session_id}/orchestration/tasks/{task_id}/dispatch",
        dependencies=_ADMIN_WITH_ORIGIN,
    )
    async def dispatch_orchestration_task(
        session_id: str, task_id: str, payload: OrchestrationTaskDispatchRequest
    ) -> dict[str, Any]:
        """把 ready 任务派发给指定参与者（只读回合；任务经收尾块结算）。"""
        rt = get_runtime()
        _run, task_view = _orch_session_task(session_id, task_id)
        lock = state.lock(session_id)
        if lock.locked():
            raise HTTPException(
                status_code=409,
                detail={"code": "GROUP_BUSY", "message": "群聊正在执行中，请稍后再试"},
            )
        async with lock:
            log = await _open(rt, session_id)
            _require_group_log(log)
            try:
                pid = agent_group.resolve_participant_ref(
                    log.meta.participants, payload.participant
                )
                result = await _group_dispatch(
                    rt,
                    session_id,
                    log,
                    prompt=payload.prompt or str(task_view.get("spec") or ""),
                    targets=[pid],
                    routing=None,
                    mode="readonly",
                    emit=_noop_emit,
                    task_bindings={pid: task_id},
                )
            except GroupError as exc:
                raise _group_http_error(exc) from exc
            result["task"] = state.orchestration.get_task(task_id)
            result["orchestration"] = _orchestration_view(session_id)
            return result

    @api.post(
        "/sessions/{session_id}/orchestration/tasks/{task_id}/gate",
        dependencies=_ADMIN_WITH_ORIGIN,
    )
    async def create_orchestration_gate(
        session_id: str, task_id: str, payload: OrchestrationTaskGateRequest
    ) -> dict[str, Any]:
        """给 pending/ready 任务加决策门禁：任务转 blocked，直到第一次决议生效。"""
        rt = get_runtime()
        log = await _open(rt, session_id)
        _require_group_log(log)
        run, _task = _orch_session_task(session_id, task_id)
        gate = state.orchestration.create_gate(
            run["id"],
            task_id,
            question=payload.question,
            options=payload.options,
        )
        return {"gate": gate, "task": state.orchestration.get_task(task_id)}

    @api.post(
        "/sessions/{session_id}/orchestration/gates/{gate_id}/resolve",
        dependencies=_ADMIN_WITH_ORIGIN,
    )
    async def resolve_orchestration_gate(
        session_id: str, gate_id: str, payload: OrchestrationGateResolveRequest
    ) -> dict[str, Any]:
        """决议门禁：第一次决议生效；重复同答案幂等，不同答案 409 ANSWER_CONFLICT。"""
        rt = get_runtime()
        log = await _open(rt, session_id)
        _require_group_log(log)
        run = _orch_session_run(session_id)
        gate = state.orchestration.get_gate(gate_id)
        if gate is None or gate["run_id"] != run["id"]:
            raise HTTPException(
                status_code=404,
                detail={"code": "GATE_NOT_FOUND", "message": f"未知门禁：{gate_id}"},
            )
        resolved = state.orchestration.resolve_gate(gate_id, payload.resolution)
        return {
            "gate": resolved,
            "task": state.orchestration.get_task(str(resolved["task_id"])),
            "orchestration": _orchestration_view(session_id),
        }

    def _orch_raise(exc: OrchestrationError) -> HTTPException:
        return HTTPException(
            status_code=exc.status, detail={"code": exc.code, "message": exc.message}
        )

    def _orch_participant_aliases(log: Any, participant_id: str) -> list[str]:
        """参与者的可寻址别名（id、显示名、`: ` 后的短名），用于收件箱匹配与防自回显。"""
        aliases = [participant_id]
        participant = agent_group.find_participant(log.meta.participants, participant_id)
        if participant is not None:
            name = (participant.name or "").strip()
            if name and name not in aliases:
                aliases.append(name)
        try:
            _kind, value = agent_group.participant_agent(participant_id)
        except GroupError:
            value = ""
        if value and value not in aliases:
            aliases.append(value)
        return aliases

    def _orch_reader_context(
        log: Any, run: dict[str, Any], reader: str
    ) -> tuple[str, dict[str, Any]]:
        """把读者引用解析成规范读者标识 + 收件箱匹配上下文（participant/dispatch_id/aliases）。"""
        raw = (reader or "").strip() or "user"
        coordinator = str(run.get("coordinator") or "user")
        if raw.lower().startswith("dispatch:"):
            dispatch_id = raw.split(":", 1)[1].strip()
            dispatch = state.orchestration.get_dispatch(dispatch_id)
            if dispatch is None or dispatch["run_id"] != run["id"]:
                raise HTTPException(
                    status_code=404,
                    detail={"code": "DISPATCH_NOT_FOUND", "message": f"未知派发：{dispatch_id}"},
                )
            participant = str(dispatch["participant"])
            return (
                f"dispatch:{dispatch_id}",
                {
                    "participant": participant,
                    "dispatch_id": dispatch_id,
                    "aliases": _orch_participant_aliases(log, participant),
                },
            )
        if is_coordinator_address(raw, coordinator):
            aliases = sorted({"user", "coordinator", coordinator})
            return coordinator, {"participant": None, "dispatch_id": None, "aliases": aliases}
        try:
            pid = agent_group.resolve_participant_ref(log.meta.participants, raw)
        except GroupError as exc:
            raise _group_http_error(exc) from exc
        return pid, {
            "participant": pid,
            "dispatch_id": None,
            "aliases": _orch_participant_aliases(log, pid),
        }

    def _orch_resolve_address(
        participants: Any, run: dict[str, Any] | None, raw_to: str, message_type: str
    ) -> tuple[str, dict[str, Any] | None]:
        """解析收件人地址成规范地址；返回 `(规范地址, 命中的派发或 None)`。

        支持 `run:<id>` / `dispatch:<id>` / `@all` / 参与者引用 / 协调者地址；
        尚无运行时，只有空地址会留给 `send_message` 自动建 Run，其它地址报 404。
        """
        coordinator = str((run or {}).get("coordinator") or "user")
        if not (raw_to or "").strip() and run is None:
            return "", None
        try:
            parsed = parse_message_address(raw_to, run_id=str(run["id"]) if run else None)
        except OrchestrationError as exc:
            raise _orch_raise(exc) from exc
        if parsed.kind in ("run", "all"):
            if parsed.kind == "run" and (run is None or parsed.value != str(run["id"])):
                raise HTTPException(
                    status_code=404,
                    detail={
                        "code": "RUN_NOT_FOUND",
                        "message": f"未知运行：{parsed.value or raw_to}",
                    },
                )
            if message_type == "worker_done":
                raise HTTPException(
                    status_code=400,
                    detail={"code": "INVALID_ADDRESS", "message": "worker_done 不能发给群组地址"},
                )
            return parsed.canonical, None
        if parsed.kind == "dispatch":
            dispatch = state.orchestration.get_dispatch(parsed.value) if run is not None else None
            if dispatch is None or run is None or dispatch["run_id"] != run["id"]:
                raise HTTPException(
                    status_code=404,
                    detail={"code": "DISPATCH_NOT_FOUND", "message": f"未知派发：{parsed.value}"},
                )
            if dispatch["status"] not in ("dispatched", "waiting"):
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "DISPATCH_NOT_ACTIVE",
                        "message": f"派发已结算（{dispatch['status']}），不能再投递消息",
                    },
                )
            return parsed.canonical, dispatch
        if is_coordinator_address(parsed.value, coordinator):
            return coordinator, None
        try:
            pid = agent_group.resolve_participant_ref(participants, parsed.value)
        except GroupError as exc:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "INVALID_ADDRESS",
                    "message": f"无法解析收件人地址：{parsed.value}",
                },
            ) from exc
        return pid, None

    def _orch_notify_delivery(
        session_id: str,
        run: dict[str, Any] | None,
        canonical_to: str,
        dispatch: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        """消息投递与 ask 唤醒联动：目标派发仍 `waiting` 且无待决提问时立即安排续跑。

        等待答复中的派发（有 `pending` 提问）不会被打断，消息入收件箱，在答复唤醒
        续跑时随答复一并投递；返回每个命中派发的投递状态供调用方展示。
        """
        if run is None:
            return []
        coordinator = str(run.get("coordinator") or "user")
        clean_to = (canonical_to or "").strip().lower()
        group_address = clean_to in (ADDRESS_ALL, f"run:{str(run['id']).lower()}")
        targets: list[dict[str, Any]] = []
        if dispatch is not None:
            current = state.orchestration.get_dispatch(str(dispatch["id"]))
            if current is not None:
                targets = [current]
        elif group_address:
            targets = [
                item
                for item in state.orchestration.list_dispatches(str(run["id"]))
                if item.get("status") == "waiting"
            ]
        elif canonical_to and not is_coordinator_address(canonical_to, coordinator):
            targets = [
                item
                for item in state.orchestration.list_dispatches(str(run["id"]))
                if item.get("participant") == canonical_to and item.get("status") == "waiting"
            ]
        deliveries: list[dict[str, Any]] = []
        for target in targets:
            dispatch_id = str(target["id"])
            latest = state.orchestration.latest_question_for_dispatch(dispatch_id)
            pending_question: str | None = None
            wake_requested = False
            if latest is not None and latest.get("status") == "pending":
                pending_question = str(latest["id"])
            elif target["status"] == "waiting" and (
                latest is None or latest.get("status") == "answered"
            ):
                wake_requested = _schedule_resume(session_id, dispatch_id)
            deliveries.append(
                {
                    "dispatch_id": dispatch_id,
                    "participant": target["participant"],
                    "dispatch_status": target["status"],
                    "pending_question": pending_question,
                    "wake_requested": wake_requested,
                }
            )
        return deliveries

    @api.post("/sessions/{session_id}/orchestration/messages", dependencies=_ADMIN_WITH_ORIGIN)
    async def send_orchestration_message(
        session_id: str, payload: OrchestrationMessageSendRequest
    ) -> dict[str, Any]:
        """写一条编排邮件（coordinator/用户）：解析收件人/线程；回复未决提问时自动答复并唤醒。"""
        rt = get_runtime()
        log = await _open(rt, session_id)
        _require_group_log(log)
        run = state.orchestration.latest_run(session_id)
        canonical_to, dispatch = _orch_resolve_address(
            log.meta.participants, run, payload.to, payload.type
        )
        parent: dict[str, Any] | None = None
        if payload.reply_to:
            if run is not None:
                parent = state.orchestration.get_message(payload.reply_to)
            if run is None or parent is None or parent["run_id"] != run["id"]:
                raise HTTPException(
                    status_code=404,
                    detail={
                        "code": "MESSAGE_NOT_FOUND",
                        "message": f"被回复的消息不存在：{payload.reply_to}",
                    },
                )
        parent_payload = parent.get("payload") if parent is not None else None
        question_id = (
            str(parent_payload.get("question_id") or "") if isinstance(parent_payload, dict) else ""
        )
        if question_id and parent is not None and parent.get("type") == "question":
            question = state.orchestration.get_question(question_id)
            if question is not None and question["status"] == "pending":
                if dispatch is not None and str(dispatch["id"]) != str(question["dispatch_id"]):
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "code": "INVALID_ADDRESS",
                            "message": "回复的提问不属于该派发，不能自动答复",
                        },
                    )
                answer_text = payload.body.strip() or payload.subject.strip()
                try:
                    answered = state.orchestration.answer_question(
                        question_id, answer_text, answered_by=payload.sender
                    )
                except OrchestrationError as exc:
                    raise _orch_raise(exc) from exc
                answered_dispatch = answered.get("dispatch") or {}
                wake_requested = False
                if (
                    isinstance(answered_dispatch, dict)
                    and answered_dispatch.get("status") == "waiting"
                ):
                    wake_requested = _schedule_resume(session_id, str(answered_dispatch["id"]))
                delivery = (
                    {
                        "dispatch_id": answered_dispatch.get("id"),
                        "participant": answered_dispatch.get("participant"),
                        "dispatch_status": answered_dispatch.get("status"),
                        "pending_question": None,
                        "wake_requested": wake_requested,
                    }
                    if isinstance(answered_dispatch, dict) and answered_dispatch
                    else None
                )
                return {
                    "message": answered.get("message"),
                    "question": answered.get("question"),
                    "dispatch": answered_dispatch,
                    "task": answered.get("task"),
                    "auto_answered": question_id,
                    "deliveries": [delivery] if delivery is not None else [],
                    "orchestration": _orchestration_view(session_id),
                }
        try:
            message = state.orchestration.send_message(
                session_id,
                subject=payload.subject,
                body=payload.body,
                to_addr=canonical_to,
                message_type=payload.type,
                from_addr=payload.sender,
                reply_to=payload.reply_to,
                payload=(
                    {"dispatch_id": dispatch["id"], "participant": dispatch["participant"]}
                    if dispatch is not None
                    else None
                ),
            )
        except OrchestrationError as exc:
            raise _orch_raise(exc) from exc
        deliveries = _orch_notify_delivery(
            session_id, state.orchestration.latest_run(session_id), canonical_to, dispatch
        )
        return {
            "message": message,
            "deliveries": deliveries,
            "orchestration": _orchestration_view(session_id),
        }

    @api.get("/sessions/{session_id}/orchestration/inbox", dependencies=_ADMIN)
    async def get_orchestration_inbox(
        session_id: str, reader: str = "user", peek: bool = False, limit: int = 100
    ) -> dict[str, Any]:
        """读取某读者的未读编排邮件（默认标为已读；`peek=true` 只看不消费）。"""
        rt = get_runtime()
        log = await _open(rt, session_id)
        _require_group_log(log)
        run = state.orchestration.latest_run(session_id)
        if run is None:
            return {"run": None, "reader": (reader or "").strip() or "user", "messages": []}
        canonical, ctx = _orch_reader_context(log, run, reader)
        messages = state.orchestration.inbox(
            run["id"],
            canonical,
            participant=ctx["participant"],
            dispatch_id=ctx["dispatch_id"],
            aliases=ctx["aliases"],
            mark_read=not peek,
            limit=limit,
        )
        return {"run": run, "reader": canonical, "messages": messages}

    @api.post(
        "/sessions/{session_id}/orchestration/messages/{message_id}/ack",
        dependencies=_ADMIN_WITH_ORIGIN,
    )
    async def ack_orchestration_message(
        session_id: str, message_id: str, payload: OrchestrationMessageAckRequest
    ) -> dict[str, Any]:
        """把一条编排邮件标为某读者已读/确认（幂等；不在该读者收件箱时 404）。"""
        rt = get_runtime()
        log = await _open(rt, session_id)
        _require_group_log(log)
        run = _orch_session_run(session_id)
        message = state.orchestration.get_message(message_id)
        if message is None or message["run_id"] != run["id"]:
            raise HTTPException(
                status_code=404,
                detail={"code": "MESSAGE_NOT_FOUND", "message": f"未知消息：{message_id}"},
            )
        canonical, ctx = _orch_reader_context(log, run, payload.reader)
        if not message_reaches(
            message,
            reader=canonical,
            run_id=str(run["id"]),
            coordinator=str(run["coordinator"]),
            participant=ctx["participant"],
            dispatch_id=ctx["dispatch_id"],
            aliases=ctx["aliases"],
        ):
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "MESSAGE_NOT_FOUND",
                    "message": f"消息不在读者 {canonical} 的收件箱中：{message_id}",
                },
            )
        updated = state.orchestration.mark_message_read(message_id, canonical, ack=payload.ack)
        return {
            "message": updated,
            "reader": canonical,
            "receipts": state.orchestration.message_receipts(message_id),
        }

    @api.get("/sessions/{session_id}/orchestration/questions", dependencies=_ADMIN)
    async def list_orchestration_questions(
        session_id: str, status: str | None = None
    ) -> dict[str, Any]:
        """列出当前编排运行的 worker 提问（可按 status=pending/answered/expired 过滤）。"""
        rt = get_runtime()
        log = await _open(rt, session_id)
        _require_group_log(log)
        run = state.orchestration.latest_run(session_id)
        if run is None:
            return {"run": None, "questions": []}
        clean_status = (status or "").strip() or None
        return {
            "run": run,
            "questions": state.orchestration.list_questions(run["id"], status=clean_status),
        }

    @api.post(
        "/sessions/{session_id}/orchestration/questions/{question_id}/answer",
        dependencies=_ADMIN_WITH_ORIGIN,
    )
    async def answer_orchestration_question(
        session_id: str, question_id: str, payload: OrchestrationQuestionAnswerRequest
    ) -> dict[str, Any]:
        """答复 worker 中途提问：第一次答复生效；同答案重复提交幂等，不同答案 409。

        答复就绪后若该派发仍在 `waiting` 且无活跃执行器，立即安排唤醒同一 worker 续跑；
        群聊被占用或后端重启后的唤醒由监督器补位。
        """
        rt = get_runtime()
        log = await _open(rt, session_id)
        _require_group_log(log)
        run = _orch_session_run(session_id)
        question = state.orchestration.get_question(question_id)
        if question is None or question["run_id"] != run["id"]:
            raise HTTPException(
                status_code=404,
                detail={"code": "QUESTION_NOT_FOUND", "message": f"未知提问：{question_id}"},
            )
        result = state.orchestration.answer_question(
            question_id, payload.answer, answered_by=payload.answered_by
        )
        dispatch = result.get("dispatch") or {}
        if isinstance(dispatch, dict) and dispatch.get("status") == "waiting":
            _schedule_resume(session_id, str(dispatch["id"]))
        return {
            "question": result.get("question"),
            "dispatch": dispatch,
            "task": result.get("task"),
            "orchestration": _orchestration_view(session_id),
        }

    def _require_orch_token(request: Request) -> None:
        """本机 worker 内部通道令牌校验（`x-ua-orch-token`，共享自 report_token）。"""
        expected = state.orchestration.report_token()
        provided = request.headers.get("x-ua-orch-token", "")
        if not provided or not hmac.compare_digest(provided.encode(), expected.encode()):
            raise HTTPException(
                status_code=403,
                detail={"code": "ORCH_TOKEN_INVALID", "message": "编排上报令牌无效"},
            )

    @api.post("/internal/orchestration/dispatches/{dispatch_id}/report")
    async def report_orchestration_dispatch(
        dispatch_id: str, payload: OrchestrationReportRequest, request: Request
    ) -> dict[str, Any]:
        """worker 上报通道（本机、令牌认证）：直接结算在途派发，先到者生效。

        令牌由 `OrchestrationStore.report_token()` 持久化共享，worker 的 CLI 通过数据
        目录读取后放在 `x-ua-orch-token` 头里；不要求管理面 cookie（子进程没有）。
        """
        _require_orch_token(request)
        outcome = payload.outcome.strip().lower()
        if outcome not in WORKER_OUTCOMES:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "INVALID_OUTCOME",
                    "message": "outcome 只能是 succeeded / failed / blocked",
                },
            )
        files = [item.strip() for item in payload.files if item.strip()]
        report = WorkerReport(outcome=outcome, summary=payload.summary.strip(), files=tuple(files))
        return state.orchestration.submit_report(dispatch_id, report)

    @api.post("/internal/orchestration/dispatches/{dispatch_id}/ask")
    async def ask_orchestration_dispatch(
        dispatch_id: str, payload: OrchestrationWorkerAskRequest, request: Request
    ) -> dict[str, Any]:
        """worker 中途提问通道（本机、令牌认证）：派发转 `waiting` 并登记提问。"""
        _require_orch_token(request)
        question = state.orchestration.ask_question(
            dispatch_id,
            payload.question,
            options=payload.options,
            asked_by=payload.asked_by,
        )
        return {"question": question}

    @api.get("/internal/orchestration/questions/{question_id}")
    async def get_orchestration_question(question_id: str, request: Request) -> dict[str, Any]:
        """worker 轮询答复通道（本机、令牌认证）：`ua orchestration ask` 阻塞等待时轮询。"""
        _require_orch_token(request)
        question = state.orchestration.get_question(question_id)
        if question is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "QUESTION_NOT_FOUND", "message": f"未知提问：{question_id}"},
            )
        return {"question": question}

    @api.get("/internal/orchestration/dispatches/{dispatch_id}/inbox")
    async def get_worker_inbox(
        dispatch_id: str, request: Request, peek: bool = False, limit: int = 100
    ) -> dict[str, Any]:
        """worker 收件箱通道（本机、令牌认证）：读取发给该派发的未读邮件，默认标为已读。"""
        _require_orch_token(request)
        dispatch = state.orchestration.get_dispatch(dispatch_id)
        if dispatch is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "DISPATCH_NOT_FOUND", "message": f"未知派发：{dispatch_id}"},
            )
        run = state.orchestration.get_run(str(dispatch["run_id"]))
        if run is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "RUN_NOT_FOUND", "message": f"未知运行：{dispatch['run_id']}"},
            )
        reader = f"dispatch:{dispatch_id}"
        member = str(dispatch["participant"])
        messages = state.orchestration.inbox(
            str(run["id"]),
            reader,
            participant=member,
            dispatch_id=dispatch_id,
            aliases=[member],
            mark_read=not peek,
            limit=limit,
        )
        return {
            "dispatch_id": dispatch_id,
            "reader": reader,
            "messages": messages,
            "count": len(messages),
        }

    @api.post("/internal/orchestration/messages/{message_id}/ack")
    async def ack_worker_message(
        message_id: str, payload: OrchestrationWorkerAckRequest, request: Request
    ) -> dict[str, Any]:
        """worker 确认收到某条邮件（本机、令牌认证；按派发身份，幂等）。"""
        _require_orch_token(request)
        dispatch = state.orchestration.get_dispatch(payload.dispatch_id)
        if dispatch is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "DISPATCH_NOT_FOUND",
                    "message": f"未知派发：{payload.dispatch_id}",
                },
            )
        run = state.orchestration.get_run(str(dispatch["run_id"]))
        message = state.orchestration.get_message(message_id)
        reader = f"dispatch:{dispatch['id']}"
        if (
            run is None
            or message is None
            or message["run_id"] != run["id"]
            or not message_reaches(
                message,
                reader=reader,
                run_id=str(run["id"]),
                coordinator=str(run["coordinator"]),
                participant=str(dispatch["participant"]),
                dispatch_id=str(dispatch["id"]),
                aliases=[str(dispatch["participant"])],
            )
        ):
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "MESSAGE_NOT_FOUND",
                    "message": f"消息不在该派发收件箱中：{message_id}",
                },
            )
        updated = state.orchestration.mark_message_read(message_id, reader, ack=True)
        return {
            "message": updated,
            "reader": reader,
            "receipts": state.orchestration.message_receipts(message_id),
        }

    @api.post("/internal/orchestration/dispatches/{dispatch_id}/messages")
    async def send_worker_message(
        dispatch_id: str, payload: OrchestrationWorkerMessageRequest, request: Request
    ) -> dict[str, Any]:
        """worker 发邮件通道（本机、令牌认证）：按派发身份给协调者/群聊发消息。"""
        _require_orch_token(request)
        dispatch = state.orchestration.get_dispatch(dispatch_id)
        if dispatch is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "DISPATCH_NOT_FOUND", "message": f"未知派发：{dispatch_id}"},
            )
        if dispatch["status"] not in ("dispatched", "waiting"):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "DISPATCH_NOT_ACTIVE",
                    "message": f"派发已结算（{dispatch['status']}），不能再发消息",
                },
            )
        run = state.orchestration.get_run(str(dispatch["run_id"]))
        if run is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "RUN_NOT_FOUND", "message": f"未知运行：{dispatch['run_id']}"},
            )
        coordinator = str(run["coordinator"])
        raw_to = (payload.to or "").strip()
        target = coordinator
        if raw_to:
            try:
                parsed = parse_message_address(raw_to, run_id=str(run["id"]))
            except OrchestrationError as exc:
                raise _orch_raise(exc) from exc
            if parsed.kind == "all":
                target = "@all"
            elif parsed.kind == "run":
                if parsed.value != str(run["id"]):
                    raise HTTPException(
                        status_code=404,
                        detail={"code": "RUN_NOT_FOUND", "message": f"未知运行：{parsed.value}"},
                    )
                target = parsed.canonical
            elif parsed.kind == "dispatch":
                other = state.orchestration.get_dispatch(parsed.value)
                if other is None or other["run_id"] != run["id"]:
                    raise HTTPException(
                        status_code=404,
                        detail={
                            "code": "DISPATCH_NOT_FOUND",
                            "message": f"未知派发：{parsed.value}",
                        },
                    )
                if other["status"] not in ("dispatched", "waiting"):
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "DISPATCH_NOT_ACTIVE",
                            "message": f"目标派发已结算（{other['status']}），不能收消息",
                        },
                    )
                target = parsed.canonical
            elif is_coordinator_address(parsed.value, coordinator):
                target = coordinator
            elif any(
                str(item.get("participant")) == parsed.value
                for item in state.orchestration.list_dispatches(str(run["id"]))
            ):
                target = parsed.value
            else:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "INVALID_ADDRESS",
                        "message": (
                            "worker 通道只支持 run:<id> / dispatch:<id> / @all / "
                            f"同运行参与者 / 协调者地址：{parsed.value}"
                        ),
                    },
                )
        try:
            message = state.orchestration.send_message(
                str(dispatch["session_id"]),
                subject=payload.subject,
                body=payload.body,
                to_addr=target,
                message_type=payload.type,
                from_addr=str(dispatch["participant"]),
                reply_to=payload.reply_to,
                payload={"dispatch_id": dispatch_id, "task_id": dispatch["task_id"]},
            )
        except OrchestrationError as exc:
            raise _orch_raise(exc) from exc
        return {"message": message}

    # —— P1-B 结构化提问（`ask_user`）：与审批分表，语义是"用户回答内容"而非"是否允许" ——

    @api.get("/sessions/{session_id}/questions", dependencies=_ADMIN)
    async def pending_questions(session_id: str) -> list[dict[str, Any]]:
        """该会话当前待答的结构化问题（前端轮询；每条含 question_id/questions/timeout_at）。"""
        rt = get_runtime()
        return list(rt.questions.pending(session_id))

    @api.post("/sessions/{session_id}/questions/{question_id}/answer", dependencies=_ADMIN)
    async def answer_question(
        session_id: str, question_id: str, payload: QuestionAnswerRequest
    ) -> dict[str, Any]:
        """提交答案并唤醒等待中的 `ask_user`；长度不符 400、已答/超时 409、未知 404。"""
        rt = get_runtime()
        record = rt.questions.pending_meta(question_id)
        if record is None:
            # 已结束（已回答/超时/取消）的问题：属同一会话 → 409（重复回答），否则 404。
            closed_session = rt.questions.closed_session(question_id)
            if closed_session is None or closed_session != session_id:
                raise HTTPException(status_code=404, detail="no pending question with that id")
            raise HTTPException(status_code=409, detail="question is no longer pending")
        if record.get("session_id") != session_id:
            raise HTTPException(status_code=404, detail="no pending question with that id")
        expected = len(record.get("questions") or [])
        if len(payload.answers) != expected:
            raise HTTPException(
                status_code=400,
                detail=f"expected {expected} answers, got {len(payload.answers)}",
            )
        if not rt.questions.resolve(question_id, payload.answers):
            raise HTTPException(status_code=409, detail="question is no longer pending")
        return {"resolved": True, "question_id": question_id}

    # —— 统一授权管理（FIX-02：本机回环 + 管理凭据；不是跨设备身份鉴权）——

    @api.get("/authz", dependencies=_ADMIN)
    async def authz_snapshot(request: Request) -> dict[str, Any]:
        _approval_access(request)
        snapshot = cast(dict[str, Any], state.broker.snapshot())
        snapshot["approvals"] = [
            row
            for row in snapshot["approvals"]
            if not row.get("schedule_trigger_id")
            or (row.get("source_session_id") and session_visible(request, row["source_session_id"]))
        ]
        for row in snapshot["approvals"]:
            for field in ("source_session_id", "source_member", "execution_root"):
                row.pop(field, None)
        for key in ("approvals", "resume_intents", "audit", "grants"):
            snapshot[key] = [
                row
                for row in snapshot[key]
                if objects.visible_refs(request, row.get("session_id"), row.get("task_id"))
            ]
        return snapshot

    @api.get("/authz/grants", dependencies=_ADMIN)
    async def list_grants(request: Request) -> list[dict[str, Any]]:
        return [
            item.model_dump(mode="json")
            for item in state.broker.service.list_grants()
            if objects.visible_refs(request, item.session_id, item.task_id)
        ]

    @api.post("/authz/grants", dependencies=_ADMIN)
    async def create_grant(payload: GrantCreate, request: Request) -> dict[str, Any]:
        objects.check_grant(request, payload)
        objects.check_grant(request, state.broker.service.get_grant(payload.id))
        grant = await state.broker.service.create_grant(
            payload.id,
            scope=payload.scope,
            actor="user",
            name=payload.name,
            tools=payload.tools,
            resources=payload.resources,
            actions=payload.actions,
            max_risk=payload.max_risk,
            session_id=payload.session_id,
            task_id=payload.task_id,
            subject=payload.subject,
            expires_at=payload.expires_at,
            max_uses=payload.max_uses,
            reason=payload.reason,
        )
        return cast(dict[str, Any], grant.model_dump(mode="json"))

    @api.patch("/authz/grants/{grant_id}", dependencies=_ADMIN)
    async def update_grant(grant_id: str, payload: GrantUpdate, request: Request) -> dict[str, Any]:
        objects.check_grant(request, payload)
        objects.check_grant(request, state.broker.service.get_grant(grant_id))
        changes = {key: value for key, value in payload.model_dump().items() if value is not None}
        try:
            grant = await state.broker.service.update_grant(grant_id, **changes)
        except KeyError as exc:
            raise HTTPException(404, detail="unknown grant") from exc
        except ValueError as exc:
            raise HTTPException(400, detail=str(exc)) from exc
        return cast(dict[str, Any], grant.model_dump(mode="json"))

    @api.post("/authz/grants/{grant_id}/revoke", dependencies=_ADMIN)
    async def revoke_grant(grant_id: str, request: Request) -> dict[str, Any]:
        objects.check_grant(request, state.broker.service.get_grant(grant_id))
        try:
            grant = await state.broker.service.set_grant_status(
                grant_id, GrantStatus.REVOKED, actor="user"
            )
        except KeyError as exc:
            raise HTTPException(404, detail="unknown grant") from exc
        return cast(dict[str, Any], grant.model_dump(mode="json"))

    @api.post("/authz/deny-rules", dependencies=_ADMIN)
    async def add_deny_rule(payload: DenyRuleRequest) -> dict[str, Any]:
        rules = await state.broker.service.add_deny_rule(payload.pattern, actor="user")
        return {"deny_rules": list(rules)}

    @api.delete("/authz/deny-rules/{pattern}", dependencies=_ADMIN)
    async def remove_deny_rule(pattern: str) -> dict[str, Any]:
        rules = await state.broker.service.remove_deny_rule(pattern, actor="user")
        return {"deny_rules": list(rules)}

    @api.get("/authz/approvals", dependencies=_ADMIN)
    async def list_approvals(
        request: Request, response: Response, product: bool = False, record_id: str | None = None
    ) -> list[dict[str, Any]]:
        """原管理列表保持兼容；产品视图与单号回查只给白名单，不触发恢复。"""
        _approval_access(request)
        response.headers["Cache-Control"] = "no-store"
        if record_id is not None:
            record = state.broker.get(record_id)
            if record is None or not _approval_visible(request, record):
                raise HTTPException(
                    404, detail="授权对象不存在或未绑定", headers={"Cache-Control": "no-store"}
                )
            return [_approval_product(request, record)]
        return [
            _approval_product(request, item)
            if product
            else item.model_dump(
                mode="json", exclude={"source_session_id", "source_member", "execution_root"}
            )
            for item in state.broker.pending()
            if _approval_visible(request, item)
        ]

    @api.post("/authz/approvals/{approval_id}/decide", dependencies=_ADMIN)
    async def decide_approval(
        approval_id: str, payload: ApprovalDecision, request: Request
    ) -> JSONResponse:
        return await _decide_record(request, approval_id, payload)

    @api.post("/authz/plugin-claims", dependencies=_ADMIN)
    async def plugin_claims(payload: PluginClaimRequest) -> dict[str, bool]:
        state.broker.service.register_plugin_claim(payload.plugin_id, payload.claims, actor="user")
        return {"recorded": True}

    async def _emit_security(title: str, body: str) -> None:
        """安全事件通知是旁路；失败不得回滚管理操作。"""
        notifier = getattr(get_runtime(), "notifications", None)
        if notifier is None:
            return
        try:
            await emit_security_notice(notifier, title=title, body=body)
        except Exception:
            _LOGGER.exception("security notification failed")

    @api.post("/authz/emergency-stop", dependencies=_ADMIN)
    async def emergency_stop() -> dict[str, bool]:
        await state.broker.service.emergency_stop(actor="user")
        await _emit_security("紧急停止已启用", "所有自主执行已被管理员停止")
        return {"emergency": True}

    @api.post("/authz/emergency-resume", dependencies=_ADMIN)
    async def emergency_resume() -> dict[str, bool]:
        await state.broker.service.emergency_resume(actor="user")
        await _emit_security("紧急停止已解除", "管理员已恢复自主执行")
        return {"emergency": False}

    def _check_session_write(request: Request, session_id: str) -> None:
        if not request.state.ua_live():
            raise error_status(403, "ADMIN_TOKEN_INVALID", "设备授权已失效。")
        require_session(request, session_id)

    async def _change_session_meta(
        request: Request, session_id: str, change: Callable[[SessionLog], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any]:
        """共用会话锁读改写整份 meta。请求取消不能让线程写或补偿在锁外继续。"""

        async def commit(log: SessionLog) -> dict[str, Any]:
            _check_session_write(request, session_id)
            if log.meta.session_id != session_id or str(log.session_id) != session_id:
                raise error_status(409, "SESSION_MISMATCH", "会话记录不一致，请重新打开。")
            return await change(log)

        async with state.lock(session_id):
            # 等锁及重新打开会话期间权限可能变化；只有即将写入的部分需要防取消。
            _check_session_write(request, session_id)
            log = await _open(get_runtime(), session_id)
            operation = asyncio.create_task(commit(log))
            cancelled = False
            while not operation.done():
                try:
                    await asyncio.shield(operation)
                except asyncio.CancelledError:
                    cancelled = True
            result = operation.result()
            if cancelled:
                raise asyncio.CancelledError
            return result

    async def _update_session_fields(log: SessionLog, **fields: Any) -> dict[str, Any]:
        rt = get_runtime()
        session_id = str(log.session_id)
        if "agent_id" in fields:
            agent_id = fields["agent_id"]
            if agent_id is not None:
                if rt.unified_tasks.current_for_session(session_id):
                    raise error_status(
                        409, "SESSION_BUSY", "会话仍有未结束的任务，不能改派给外部智能体。"
                    )
                _external_card(agent_id)
            if agent_id != log.meta.agent_id:
                # 不同智能体不能续用旧的外部 CLI 线程。
                fields["agent_thread"] = None
        meta = log.meta.model_copy(update=fields)
        await rt.store.update_meta(meta)
        if "model_id" in fields or "agent_id" in fields:
            cached = state.residents.get(session_id)
            if cached is not None and _resident_idle(session_id, cached[1]):
                state.residents.pop(session_id, None)
                state.stale.discard(session_id)
            elif cached is not None:
                state.stale.add(session_id)
        return meta.model_dump(mode="json")

    @api.patch("/sessions/{session_id}")
    async def rename_session(
        session_id: str, payload: RenameSession, request: Request
    ) -> dict[str, Any]:
        return await _change_session_meta(
            request, session_id, lambda log: _update_session_fields(log, title=payload.title)
        )

    @api.post("/sessions/{session_id}/workspace", dependencies=_ADMIN_WITH_ORIGIN)
    async def bind_session_workspace(
        session_id: str, payload: SessionWorkspacePatch, request: Request
    ) -> dict[str, Any]:
        """会话创建后随时挂载/切换/取消工作区（可选 Git Worktree 隔离）。

        与 /workspace/switch 共用忙守卫和白名单校验：运行中或他人占用时明确拒绝，
        不让在途任务的文件/Shell 指向新旧两个根目录。
        """
        lock = state.lock(session_id)
        if lock.locked():
            raise error_status(409, "WORKSPACE_BUSY", "会话正忙，请稍后再切换工作区。")
        return await _change_session_meta(
            request, session_id, lambda log: _bind_idle_workspace(log, payload, request)
        )

    async def _bind_idle_workspace(
        log: SessionLog, payload: SessionWorkspacePatch, request: Request
    ) -> dict[str, Any]:
        rt = get_runtime()
        session_id = str(log.session_id)
        meta = log.meta
        occupants = [
            item for item in _workspace_occupants(state) if item["session_id"] != session_id
        ]
        if session_id in state.runners or occupants:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "WORKSPACE_BUSY",
                    "message": "工作区忙：当前会话或其他会话仍有在途任务，请稍后再切换",
                    "occupants": occupants,
                },
            )

        # 创建、驱动与换根必须串行；空闲间隙也不能把未结任务改派到另一项目。
        def ensure_idle(target: Path | None = None) -> None:
            _check_session_write(request, session_id)
            if target is not None:
                try:
                    actual = Path(payload.path or "").expanduser().resolve(strict=True)
                except (OSError, RuntimeError, ValueError) as exc:
                    raise error_status(
                        409, "WORKSPACE_MISMATCH", "项目目录已失效，请重新选择。"
                    ) from exc
                if actual != target or not resource_root_allowed(rt, target, session_id):
                    raise error_status(409, "WORKSPACE_MISMATCH", "项目目录已变化，请重新选择。")
            if blocked := _change_root_blocker(session_id, str(target) if target else None):
                raise error_status(409, "WORKSPACE_BUSY", blocked)

        if payload.detach or not payload.path:
            ensure_idle()
            # 群聊必须保留项目工作区：detach 后 `personal=True, cwd=None` 会让派发落在
            # 个人目录，写任务/合并因 NOT_GIT_REPO / WORKSPACE_MISMATCH 失败。
            if getattr(meta, "kind", "chat") == "group":
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "GROUP_WORKSPACE_REQUIRED",
                        "message": "群聊会话必须保留项目工作区，不能移出工作区归属",
                    },
                )
            updated = meta.model_copy(update={"personal": True, "cwd": None})
            try:
                await rt.store.update_meta(updated)
                ensure_idle()
                # 立即切到个人目录，避免界面已是个人会话而文件/终端仍指向旧项目；
                # 若部署把 data_dir 放在项目内导致目录重叠，安全降级为后续发消息时拦截写入。
                try:
                    rt.ensure_session_workspace(
                        session_id, updated, rebind=True, blocker=lambda: None
                    )
                except WorkspaceBindingError as exc:
                    _LOGGER.warning("取消挂载后个人目录不可用：%s", exc)
            except Exception:
                await rt.store.update_meta(meta)
                raise
            _drop_idle_residents()
            return updated.model_dump(mode="json")

        allowed = {
            Path(option["path"]).resolve(): option  # noqa: ASYNC240
            for option in rt.workspace_options()
        }
        candidate = Path(payload.path).expanduser().resolve()  # noqa: ASYNC240
        option = allowed.get(candidate)
        if option is None or not option.get("exists"):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "WORKSPACE_NOT_ALLOWED",
                    "message": "工作区不在允许列表中或目录不存在",
                    "allowed": [str(path) for path in sorted(allowed)],
                },
            )
        if payload.worktree:
            from universal_agent.bootstrap.worktree_git import git_head_commit, git_root

            ensure_idle()
            if rt.worktrees is None:
                raise HTTPException(status_code=400, detail="当前运行模式不支持 Git Worktree")
            if git_root(candidate) != candidate:
                raise HTTPException(
                    status_code=400, detail="所选目录必须是 Git 仓库根目录，才能创建工作树"
                )
            if git_head_commit(candidate) is None:
                raise HTTPException(
                    status_code=400, detail="Git 仓库还没有有效提交，无法创建工作树"
                )
            result = await rt.worktrees.create(
                session_id=session_id,
                label=candidate.name or "worktree",
                reason=meta.title or "会话级 Git 工作树",
                mode="git",
                source_root=candidate,
            )
            if result.get("ok") is not True:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "WORKTREE_CREATE_FAILED",
                        "message": result.get("error") or "创建 Git 工作树失败",
                    },
                )
            updated = meta.model_copy(update={"personal": False, "cwd": result["path"]})
            await rt.store.update_meta(updated)
            _drop_idle_residents()
            return updated.model_dump(mode="json")

        ensure_idle(candidate)
        old_root = None
        updated = meta.model_copy(update={"personal": False, "cwd": str(candidate)})
        try:
            await rt.store.update_meta(updated)
            ensure_idle(candidate)
            old_root = rt.execution.workspace.root
            rt.switch_workspace(candidate)
            if rt.execution.workspace.root != candidate:
                raise error_status(409, "WORKSPACE_MISMATCH", "实际执行目录已变化，请重新选择。")
            ensure_idle(candidate)
        except Exception:
            try:
                if old_root is not None and rt.execution.workspace.root != old_root:
                    if not resource_root_allowed(rt, old_root, session_id):
                        raise error_status(
                            409, "WORKSPACE_MISMATCH", "原执行目录已失效，请重新挂载。"
                        )
                    rt.switch_workspace(old_root)
                    rt._persist_workspace_choice(old_root)
            finally:
                await rt.store.update_meta(meta)
            raise
        _drop_idle_residents()
        return updated.model_dump(mode="json")

    @api.patch("/sessions/{session_id}/model")
    async def set_session_model(
        session_id: str, payload: SessionModelPatch, request: Request
    ) -> dict[str, Any]:
        """切换会话使用的模型档案（下一轮生效）；`model_id=null` 回到跟随默认模型。"""
        model_id = payload.model_id or None
        if model_id is not None:
            catalog = _load_catalog()
            if catalog.find(model_id) is None:
                raise HTTPException(status_code=404, detail=f"unknown model: {model_id}")
        return await _change_session_meta(
            request, session_id, lambda log: _update_session_fields(log, model_id=model_id)
        )

    @api.patch("/sessions/{session_id}/agent", dependencies=_ADMIN_WITH_ORIGIN)
    async def set_session_agent(
        session_id: str, payload: SessionAgentPatch, request: Request
    ) -> dict[str, Any]:
        """切换会话绑定的智能体（下一轮生效）：`agent_id=null` 回到内置阿墨。"""
        lock = state.lock(session_id)
        if lock.locked() or session_id in state.runners:
            raise HTTPException(
                status_code=409,
                detail={"code": "SESSION_BUSY", "message": "会话正在运行，无法切换智能体"},
            )
        agent_id = (payload.agent_id or "").strip() or None

        async def handoff(log: SessionLog) -> dict[str, Any]:
            # 会话锁管 turn，创建锁还要挡住不持 turn 锁的控制请求。先原子摘下
            # 空闲写者，再异步换元数据；失败可从原记录重建，脏日志则禁止交接。
            async with state.create_lock(session_id):
                _check_session_write(request, session_id)
                cached = state.residents.get(session_id)
                if agent_id is not None and cached is not None:
                    if not _resident_idle(session_id, cached[1]):
                        raise error_status(409, "SESSION_BUSY", "会话日志尚未保存，暂不能改派。")
                    state.residents.pop(session_id)
                    state.stale.discard(session_id)
                return await _update_session_fields(log, agent_id=agent_id)

        return await _change_session_meta(request, session_id, handoff)

    @api.delete("/sessions/{session_id}")
    async def delete_session(session_id: str) -> dict[str, bool]:
        rt = get_runtime()
        # 正在跑的会话不能删：删除只是把目录移进 _trash，运行中的 Agent 仍持有旧路径，
        # 后续 flush 会在原地重建文件，得到一个"删了但又冒出来"的幽灵会话。
        if state.lock(session_id).locked() or session_id in state.runners:
            raise HTTPException(status_code=409, detail="session is running a turn")
        # 常驻 Agent 持有这个会话的 log。删了会话却留着它，下一次投递会往一个
        # 已经被移进 _trash 的路径里写，得到"删了但又冒出来"的幽灵会话。
        async with state.lock(session_id):
            await rt.authorization.begin_session_delete(session_id)
            meter.usage.pop(session_id, None)
            state.residents.pop(session_id, None)
            state.group_runs.pop(session_id, None)
            state.stale.discard(session_id)
            try:
                await rt.store.delete(SessionId(session_id))
            except (SessionError, OSError) as exc:
                await rt.reconcile_session_delete(session_id)
                if isinstance(exc, SessionError):
                    raise HTTPException(status_code=404, detail="会话不存在") from exc
                raise BindingUnavailable from None
            await rt.authorization.finish_session_delete(session_id, removed=True)
        state.locks.pop(session_id, None)
        state.release_create_lock(session_id)
        # TASK-04：会话锁统一到 runtime.session_locks。这里**刻意不删**共享锁条目：
        # 上面的 locked() 检查与 store.delete() 之间有 await，期间可能有新 turn 占用该锁；
        # 若此刻 pop，新 turn 持有的旧 Lock 与后续新建的 Lock 会并存，反而破坏互斥。
        # 一个未使用的空 Lock 只是常量级内存，远小于双锁带来的状态覆盖风险。
        return {"deleted": True}

    # —— FE 产品接口层：补齐新后端尚未覆盖的产品 API ——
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
    register_heartbeat_routes(api, deps, objects)

    @api.get("/skills")
    async def skills() -> list[dict[str, Any]]:
        runtime = get_runtime()
        return [runtime.skill_status(skill.name) for skill in runtime.skills.all()]

    @api.get("/skills/errors")
    async def skill_errors() -> list[dict[str, str]]:
        """没能加载的 SKILL.md。

        坏技能不再让启动失败（见 `skill/skill.py`），但必须让它**看得见**：
        否则用户看到的现象是"技能放进去了却没生效"，而原因既不在日志也不在界面。
        """
        return [
            {"path": str(error.path), "message": error.message}
            for error in get_runtime().skills.errors
        ]

    from universal_agent.interfaces.api.plugin_routes import plugin_router

    api.include_router(plugin_router(get_runtime), dependencies=_ADMIN_WITH_ORIGIN)

    @api.get("/extensions", dependencies=_ADMIN_WITH_ORIGIN)
    async def extensions_status() -> dict[str, Any]:
        """统一扩展能力视图：Skill 与 MCP 同一套六态语义与启停状态。"""
        return get_runtime().extensions_status()

    @api.post("/skills/install", dependencies=_ADMIN_WITH_ORIGIN)
    async def skill_install(payload: SkillInstallRequest) -> dict[str, Any]:
        """从本地技能目录或 ZIP 包导入/更新技能；路径被限制在工作区/数据/技能目录内。"""
        runtime = get_runtime()
        try:
            return runtime.install_skill_from_path(
                payload.path, name=payload.name, overwrite=payload.overwrite
            )
        except SkillError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (KeyError, ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.post("/skills/{name}", dependencies=_ADMIN_WITH_ORIGIN)
    async def set_skill(name: str, payload: WorldToggle) -> dict[str, Any]:
        """启用/禁用一个 Skill（与 MCP 独立，状态持久化）。"""
        try:
            result = get_runtime().set_skill_enabled(name, payload.enabled)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not result.get("ok", True):
            raise HTTPException(status_code=409, detail=result.get("reason", "skill toggle failed"))
        return result

    @api.delete("/skills/{name}", dependencies=_ADMIN_WITH_ORIGIN)
    async def delete_skill(name: str) -> dict[str, Any]:
        """卸载已安装的 Skill（删除技能目录并撤销激活）。"""
        try:
            return get_runtime().uninstall_skill(name)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except SkillError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @api.get("/skills/{name}/resources")
    async def skill_resource(name: str, path: str = "") -> dict[str, Any]:
        """只读查看技能附属资源（与 read_skill_resource 工具同一套目录边界校验）。"""
        runtime = get_runtime()
        if not runtime.skill_status(name)["installed"]:
            raise HTTPException(status_code=404, detail=f"unknown skill {name!r}")
        return runtime.read_skill_resource(name, path)

    def _workspaces_view(rt: Runtime) -> dict[str, Any]:
        """工作区完整视图：可见候选 + 已隐藏候选（供恢复入口）。"""
        return {
            "current": rt.settings.workspace.resolve().as_posix(),
            "options": rt.workspace_options(),
            "hidden": rt.hidden_workspace_options(),
        }

    @api.get("/workspaces")
    async def workspaces() -> dict[str, Any]:
        """工作区候选。当前项排在首位，前端下拉直接渲染。"""
        return _workspaces_view(get_runtime())

    @api.delete("/workspaces", dependencies=_ADMIN_WITH_ORIGIN)
    async def workspace_hide(payload: WorkspaceHideRequest) -> dict[str, Any]:
        """从候选列表隐藏目录：不删磁盘文件、不删登记、不改 UA_WORKSPACES。"""
        rt = get_runtime()
        try:
            rt.hide_workspace(payload.path)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _workspaces_view(rt)

    @api.post("/workspaces/delete", dependencies=_ADMIN_WITH_ORIGIN)
    async def workspace_delete(payload: WorkspaceDeleteRequest) -> dict[str, Any]:
        """永久删除目录与内容；独立入口避免旧版隐藏请求误删磁盘。"""
        rt = get_runtime()
        try:
            await rt.delete_workspace(payload.path, confirm_path=payload.confirm_path)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _workspaces_view(rt)

    @api.post("/workspaces/restore", dependencies=_ADMIN_WITH_ORIGIN)
    async def workspace_restore(payload: WorkspaceRestoreRequest | None = None) -> dict[str, Any]:
        """恢复已隐藏的工作区候选；`path` 为空/省略表示全部恢复。"""
        rt = get_runtime()
        path = payload.path if payload is not None else None
        rt.restore_workspaces([path] if path else None)
        return _workspaces_view(rt)

    @api.get("/worktrees")
    async def worktrees() -> dict[str, Any]:
        """各会话当前绑定的 Git 工作树摘要，供侧栏逐会话标注。"""
        rt = get_runtime()
        return {"items": rt.worktrees.list_active() if rt.worktrees is not None else []}

    @api.post("/workspaces", dependencies=_ADMIN_WITH_ORIGIN)
    async def workspace_add(payload: WorkspaceSwitchRequest) -> dict[str, Any]:
        """登记用户从本机挑的项目目录：加入候选白名单，可绑定到新会话。"""
        try:
            return get_runtime().add_workspace(payload.path)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.post("/workspaces/pick", dependencies=_ADMIN_WITH_ORIGIN)
    async def workspace_pick(payload: WorkspacePickRequest | None = None) -> dict[str, Any]:
        """调起本机系统文件夹选择框；用户取消时 path 为 None。"""
        from universal_agent.interfaces.api.workspace_picker import pick_folder

        initial = payload.initial if payload is not None else None
        try:
            return {"path": await asyncio.to_thread(pick_folder, initial)}
        except RuntimeError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc

    @api.post("/workspaces/create", dependencies=_ADMIN_WITH_ORIGIN)
    async def workspace_create(payload: WorkspaceCreateRequest) -> dict[str, Any]:
        """新建一个本机项目文件夹并登记为工作区，供当前会话直接挂载。"""
        try:
            return get_runtime().create_workspace(payload.name, payload.parent)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.get("/update/status")
    async def update_status() -> dict[str, Any]:
        """自动更新状态：当前版本、远端最新版本、是否有新版本。"""
        from universal_agent.interfaces.api.server import app_home
        from universal_agent.interfaces.desktop import updater

        return updater.status(app_home())

    @api.post("/update/check", dependencies=_ADMIN_WITH_ORIGIN)
    async def update_check() -> dict[str, Any]:
        """强制向更新源检查一次新版本。"""
        from universal_agent.interfaces.api.server import app_home
        from universal_agent.interfaces.desktop import updater

        return updater.status(app_home(), force=True)

    @api.post("/update/apply", dependencies=_ADMIN_WITH_ORIGIN)
    async def update_apply() -> dict[str, Any]:
        """下载新版安装包、校验 SHA-256，并拉起独立更新进程覆盖当前安装；本进程随后退出。"""
        import threading

        from universal_agent.interfaces.api.server import app_home
        from universal_agent.interfaces.desktop import updater

        home = app_home()
        target = updater.install_dir()
        if target is None:
            raise HTTPException(status_code=400, detail="仅打包后的桌面版支持自更新")
        st = updater.status(home, force=True)
        if not st.get("available"):
            return {"ok": False, "message": "当前已是最新版本", "status": st}
        manifest = updater.fetch_manifest()
        cache = home / "data" / "updates"
        for old in cache.glob("UniversalAgent-*-Setup.exe"):
            old.unlink(missing_ok=True)
        setup = await asyncio.to_thread(updater.download_setup, manifest, cache)
        updater.spawn_applier(setup, target, os.getpid())
        # 给 HTTP 响应留时间发出，再退出本后端；独立进程等这个 PID 消失后覆盖安装。
        threading.Timer(1.0, lambda: os._exit(0)).start()
        return {
            "ok": True,
            "version": manifest.get("version"),
            "message": "新版已下载，正在自动更新并重启，请稍候…",
        }

    @api.post("/workspace/switch", dependencies=_ADMIN_WITH_ORIGIN)
    async def workspace_switch(payload: WorkspaceSwitchRequest) -> dict[str, Any]:
        """切换工作区。只允许白名单里的路径，越界返回 400 而不是静默失败。

        忙时明确拒绝（409）并列出占用者，而不是静默切换——运行中换工作区会让在途
        任务/记忆/文件工具/附件/spill/子代理指向新旧两个根目录。真正的切换动作在
        application.py（`Runtime.switch_workspace`，另一 Agent 负责），这里只做 API
        层在途占用守卫。
        """
        rt = get_runtime()
        occupants = _workspace_occupants(state)
        if occupants:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "WORKSPACE_BUSY",
                    "message": "工作区忙：仍有在途任务/会话占用当前工作区，拒绝切换",
                    "occupants": occupants,
                },
            )
        try:
            result = rt.switch_workspace(payload.path)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # 常驻 Agent 的 `sources` 里握着**旧** workspace 的 `MemorySource`（它只在
        # `rt.agent()` 里现造，`rebind_agent` 不换 sources）。不清掉，切过去之后它还会
        # 把上一个项目的记忆注入这一轮的 system——串用换了个地方发生而已。
        _drop_idle_residents()
        return result

    register_file_routes(api, deps)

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
                detail="home world 未启用（UA_HOME_WORLD 需为 mock/mqtt/ha 之一）",
            )
        return store

    def home_snapshot_payload(store: Any, snapshot: HomeSnapshot) -> dict[str, Any]:
        data = snapshot.model_dump(mode="json")
        # 最后回报时间：MqttHomeStore 有（D-042 批准的元数据），其他实现如实缺省。
        data["updated_at"] = store.updated_at() if hasattr(store, "updated_at") else {}
        return data

    @api.get("/api/home/entities")
    async def home_entities() -> dict[str, Any]:
        store = get_home_store()
        return home_snapshot_payload(store, store.observe())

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
                "counts": {},
                "online": 0,
                "total": 0,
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
        store = get_home_store()

        async def generator() -> AsyncIterator[bytes]:
            last_revision: int | None = None
            while True:
                if await request.is_disconnected():
                    break
                snapshot = store.observe()
                if snapshot.revision != last_revision:
                    last_revision = snapshot.revision
                    data = home_snapshot_payload(store, snapshot)
                    yield sse_frame("snapshot", data).encode()
                else:
                    yield b": keepalive\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(generator(), media_type="text/event-stream")

    register_unified_task_routes(api, deps, _ADMIN_SESSION)
    register_memory_routes(api, deps)
    register_task_routes(api, deps)
    register_ops_routes(api, deps)
    register_llm_trace_routes(api, deps, _require_admin)
    register_notification_routes(api, deps, _ADMIN)
    register_voice_routes(api, deps, _ADMIN)
    register_terminal_routes(api, deps, _ADMIN)
    # env 环境变量管理：值只写不读（PUT 只落存储，响应永不回显）；沿用管理面守卫。
    register_env_routes(api, deps, _ADMIN)
    # 桌宠可视化：只读轨迹总线（SSE），鉴权沿用管理面守卫。
    register_pet_routes(api, deps, _ADMIN)
    # 智能体发现（Agent Hub M0）：只读探测本机 CLI + 启用/自定义登记，不启动外部智能体。
    register_agent_routes(api, deps, _ADMIN)
    _mount_ui(api, state.settings.ui_dir, admin_token)

    return api


__all__ = ["create_app"]
