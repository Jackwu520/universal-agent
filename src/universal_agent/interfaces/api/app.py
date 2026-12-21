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
import hmac
import inspect
import ipaddress
import json
import logging
import mimetypes
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from universal_agent.agent.context.session import commands
from universal_agent.agent.context.session.events import SessionEventType
from universal_agent.agent.context.session.goal import SessionGoalService, fold_goal
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.projection import goal_of, latest_todos
from universal_agent.agent.intelligence.contracts.types import ImageBlock
from universal_agent.agent.intelligence.routing.registry import LlmRegistry
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.exceptions.errors import ConfigError, SessionError
from universal_agent.agent.kernel.types.cancel import CancelCause
from universal_agent.agent.kernel.types.execution import ToolExecution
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
from universal_agent.agent.kernel.types.task import (
    PlanMode,
    PlanStep,
    TaskActor,
    TaskCategory,
    TaskSource,
    TaskVerification,
    UnifiedTaskStatus,
)
from universal_agent.agent.runtime.agent.inbox import InboxKind
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentStatus
from universal_agent.agent.runtime.heartbeat.contracts import (
    HeartbeatBudget,
    HeartbeatCheckRequest,
    HeartbeatNotificationPref,
    HeartbeatRunResult,
    HeartbeatScheduleMode,
    ResourcePolicy,
    ScheduleOwner,
)
from universal_agent.agent.runtime.heartbeat.service import HeartbeatError
from universal_agent.agent.runtime.state.events import (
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
    NoticeRaised,
)
from universal_agent.agent.runtime.task.driver import DRIVER_INBOX_SOURCE, assess_task
from universal_agent.agent.runtime.task.service import TaskManagementError
from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.capabilities.tools.registry.registry import sanitize_tool_name
from universal_agent.extensions.worlds.home.model import EntityType, HomeError

# FE 产品接口层（补齐新后端尚未覆盖的产品 API）
from universal_agent.interfaces.api.product_support import (
    EVENT_APPROVAL_DECIDED,
    EVENT_APPROVAL_REQUESTED,
    NOTICE_STREAM_EVENTS,
    ApiDeps,
    NoticeHistory,
)
from universal_agent.interfaces.api.product_views import (
    approval_payload,
    recovery_view,
    sanitize_event_data,
    settings_diagnostic_view,
    settings_with_budget,
    task_projection,
)
from universal_agent.interfaces.api.routes_llm_trace import register_llm_trace_routes
from universal_agent.interfaces.api.routes_memory import register_memory_routes
from universal_agent.interfaces.api.routes_ops import register_ops_routes
from universal_agent.interfaces.api.routes_tasks import register_task_routes
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.bootstrap.lifecycle import LifecycleState, ServicePhase
from universal_agent.platform.bootstrap.notification_wiring import (
    EVENT_NOTIFICATION,
    emit_security_notice,
)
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
from universal_agent.platform.infrastructure.notifications.contracts import NoticeAction
from universal_agent.platform.infrastructure.observability.metrics import SessionMetrics
from universal_agent.security.authorization.contracts import (
    ApprovalDecisionScope,
    GrantScope,
    GrantStatus,
    ResumeStatus,
    RiskLevel,
)
from universal_agent.security.policy.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    PermissionMode,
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


class CreateUnifiedTaskRequest(BaseModel):
    """用户/可信入口创建统一任务；权威验收条件只能从这里写入。"""

    task_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=240)
    objective: str = Field(min_length=1, max_length=2_000)
    description: str = ""
    category: TaskCategory = TaskCategory.IMMEDIATE
    priority: int = Field(default=50, ge=0, le=100)
    requirements: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    deliverables: list[str] = Field(default_factory=list)
    conditions: list[AcceptanceCondition] = Field(default_factory=list)
    authorization_ref: str | None = None
    session_id: str | None = None


class AmendUnifiedTaskRequest(BaseModel):
    objective: str | None = Field(default=None, max_length=2_000)
    requirements: list[str] | None = None
    constraints: list[str] | None = None
    deliverables: list[str] | None = None
    conditions: list[AcceptanceCondition] | None = None
    expected_revision: int | None = Field(default=None, ge=1)
    reason: str = ""
    # FIX-05：MODEL 提案的显式确认令牌；界面确认走 /brief-change/confirm，
    # 这里保留直连 PATCH 的等价通道（替代手工在 reason 里拼 CONFIRM:<token>）。
    confirm_token: str | None = Field(default=None, max_length=64)


class BriefChangeDecisionRequest(BaseModel):
    """CLOSE-03：用户确认/拒绝提案时携带**页面实际展示**的提案指纹。

    后端与当前存储的提案比对，不一致返回 409（提案已被替换或已处理），
    保证"用户看到 A → 确认/拒绝 A"，无论后台是否已更新为提案 B。
    """

    proposal_hash: str = Field(min_length=8, max_length=128)
    reason: str = Field(default="", max_length=500)


class UnifiedTaskControlRequest(BaseModel):
    reason: str = ""


class UnifiedTaskAutonomyRequest(BaseModel):
    enabled: bool
    direction: str | None = None
    max_rounds: int | None = Field(default=None, ge=0)


class UnifiedTaskVerifyRequest(BaseModel):
    verified: bool
    reason: str = ""
    evidence: list[str] = Field(default_factory=list)


class UnifiedTaskPlanRequest(BaseModel):
    steps: list[PlanStep]
    mode: PlanMode | None = None


class NewSession(BaseModel):
    title: str | None = None
    # 个人会话：不加载项目 AGENTS.md。聊天 UI 新建的会话默认置 True，
    # 避免默认 cwd 恰好是服务安装仓库时无端继承其项目规范；真正进入项目工作
    # （从 /workspaces 候选里明确选一个）传 personal=false + workspace_root，规则完整加载。
    personal: bool = False
    # R09：项目会话必须绑定工作区。缺省保持向后兼容（沿用当前工作区）；
    # 前端创建项目会话时必传，后端按 UA_WORKSPACES 允许列表规范化校验。
    workspace_root: str | None = Field(default=None, max_length=1_000)


class ExternalToolsToggle(BaseModel):
    enabled: bool


class RenameSession(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class AttachmentRef(BaseModel):
    """一条已上传附件的引用（前端从 `/attachments` 的响应原样带回）。

    只带标识与元数据，不带字节：后端按 id 在磁盘上重新定位，绝不信任调用方
    传来的路径——那样等于把任意路径读的能力交给前端。
    """

    attachment_id: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=200)
    category: str | None = Field(default=None, max_length=20)
    mime: str | None = Field(default=None, max_length=100)
    text_path: str | None = Field(default=None, max_length=500)
    workspace_path: str | None = Field(default=None, max_length=500)


class SendMessage(BaseModel):
    text: str = Field(min_length=1)
    # 随消息一起发送的附件引用（聊天窗口粘贴/上传）。默认空，纯文本输入不变。
    attachments: list[AttachmentRef] = Field(default_factory=list, max_length=20)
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
    scope: ApprovalDecisionScope = ApprovalDecisionScope.ONCE
    version: int | None = None


class NoticeFeedbackRequest(BaseModel):
    action: str = Field(min_length=1, max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)


class NoticePreferencesRequest(BaseModel):
    master_enabled: bool | None = None
    channels_enabled: dict[str, bool] | None = None
    types_enabled: dict[str, bool] | None = None
    dnd_start: str | None = None
    dnd_end: str | None = None
    timezone: str | None = None
    similar_cooldown_s: float | None = None
    proactive_daily_limit: int | None = None
    tasks_enabled: dict[str, bool] | None = None
    dnd_bypass_types: list[str] | None = None
    digest_enabled: bool | None = None
    digest_time: str | None = None
    digest_period_days: int | None = None
    digest_scope: list[str] | None = None


class GrantCreate(BaseModel):
    id: str = Field(min_length=1, max_length=120)
    name: str = ""
    scope: GrantScope
    tools: tuple[str, ...] = ()
    resources: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()
    max_risk: RiskLevel = RiskLevel.R2
    session_id: str | None = None
    task_id: str | None = None
    subject: str | None = None
    expires_at: datetime | None = None
    max_uses: int | None = None
    reason: str = ""


class GrantUpdate(BaseModel):
    name: str | None = None
    tools: tuple[str, ...] | None = None
    resources: tuple[str, ...] | None = None
    actions: tuple[str, ...] | None = None
    max_risk: RiskLevel | None = None
    expires_at: datetime | None = None
    max_uses: int | None = None
    subject: str | None = None
    task_id: str | None = None
    session_id: str | None = None


class DenyRuleRequest(BaseModel):
    pattern: str = Field(min_length=1, max_length=200)


class PluginClaimRequest(BaseModel):
    plugin_id: str = Field(min_length=1, max_length=120)
    claims: dict[str, Any] = Field(default_factory=dict)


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


class HeartbeatTaskCreate(BaseModel):
    """创建长期关注任务（用户控制面）。"""

    title: str = Field(min_length=1, max_length=120)
    objective: str = Field(min_length=1, max_length=2_000)
    exploration_directions: list[str] = Field(default_factory=list)
    authorization_ref: str | None = None
    scope: str | None = None
    schedule_mode: str | None = None
    interval_seconds: float | None = None
    next_check_at: str | None = None
    resource_policy: str | None = None
    priority: str = "normal"
    budget: dict[str, Any] | None = None
    notification: dict[str, Any] | None = None


class HeartbeatTaskPatch(BaseModel):
    """修改任务配置/调度时间：仅显式出现的字段生效（`model_fields_set`）。"""

    title: str | None = None
    objective: str | None = None
    exploration_directions: list[str] | None = None
    authorization_ref: str | None = None
    schedule_mode: str | None = None
    interval_seconds: float | None = None
    next_check_at: str | None = None
    resource_policy: str | None = None
    priority: str | None = None
    budget: dict[str, Any] | None = None
    notification: dict[str, Any] | None = None
    agent_schedule_allowed: bool | None = None
    schedule_owner: str | None = None
    reason: str | None = None


class HeartbeatAction(BaseModel):
    reason: str | None = None


class HeartbeatAutonomy(BaseModel):
    enabled: bool
    reason: str | None = None


_HEARTBEAT_NOT_FOUND_CODES = frozenset({"task_not_found"})
_HEARTBEAT_CONFLICT_CODES = frozenset(
    {
        "task_not_active",
        "task_cancelled",
        "task_paused",
        "user_schedule_priority",
        "config_version_mismatch",
        "agent_cannot_resume_user_paused_task",
    }
)


def resume_execution_evidence(
    events: Any,
    *,
    since_seq: int,
    tool_call_id: str | None,
    since_ts: datetime | None = None,
) -> str | None:
    """从续跑轮次的新增事件里找真实执行证据；找不到就返回 None（不得标 EXECUTED）。

    凭据消费发生在**工具执行前**的审批放行阶段（broker.approve →
    consume_approval_by_fingerprint），只证明"模型重发了同一调用且复用了批准"，
    不证明工具有没有跑、跑成没跑成。真正的执行证据只能是工具执行后落盘的
    `tool/result` 事件：

    - seq 必须大于续跑前的水位：排除原 turn 里那次"等待审批、未执行"的旧结果；
    - tool_call_id 必须匹配（同一调用）：否则别的工具成功不能替它作证；
    - 结果必须非错误，且执行阶段不是 NOT_EXECUTED/PARTIAL/UNKNOWN；
      旧日志没有 `execution` 字段时保守回退：只凭 is_error=False 不足以证明
      副作用真的发生，按"未证实"处理（fail-closed）。

    返回证据描述字符串（供审计 reason），无证据返回 None。
    """
    if not tool_call_id:
        return None
    for event in events:
        if event.type is not SessionEventType.TOOL_RESULT or event.seq <= since_seq:
            continue
        if since_ts is not None:
            ts = getattr(event, "ts", None)
            if ts is not None and ts < since_ts:
                continue
        raw = event.data.get("message")
        if not isinstance(raw, dict) or raw.get("tool_call_id") != tool_call_id:
            continue
        if raw.get("is_error") is True:
            continue
        execution = event.data.get("execution")
        if execution not in (ToolExecution.EXECUTED.value, ToolExecution.EXECUTED):
            # 旧日志 None / UNKNOWN / PARTIAL / NOT_EXECUTED 一律不算成功证据。
            continue
        code = event.data.get("code")
        if code not in (None, ""):
            continue
        return f"tool/result seq={event.seq} execution=executed"
    return None


def resume_dispatch_state(
    events: Any,
    *,
    tool_call_id: str | None,
    since_ts: datetime | None = None,
    since_seq: int = 0,
) -> str:
    """B5：判断获批调用在日志中处于哪个阶段（fail-closed）。

    返回 ``NO_CALL``/``NOT_STARTED`` 表示有明确"未执行"证据，可安全接续；
    ``UNKNOWN``/``ATTEMPTED`` 表示可能已有副作用，禁止自动重放。
    """
    if not tool_call_id:
        return "UNKNOWN"
    seen_call = False
    started = False
    has_result = False
    for event in events:
        if event.seq <= since_seq:
            continue
        if since_ts is not None:
            ts = getattr(event, "ts", None)
            if ts is not None and ts < since_ts:
                continue
        data = event.data if isinstance(event.data, dict) else {}
        if data.get("tool_call_id") != tool_call_id:
            continue
        if event.type is SessionEventType.TOOL_CALL:
            seen_call = True
        elif event.type is SessionEventType.TOOL_START:
            started = True
        elif event.type is SessionEventType.TOOL_RESULT:
            has_result = True
    if has_result or started:
        return "UNKNOWN"
    return "NOT_STARTED" if seen_call else "NO_CALL"


def _heartbeat_http_error(exc: HeartbeatError) -> HTTPException:
    """把服务层稳定错误码映射为 HTTP 状态（404 不存在 / 409 状态冲突 / 400 校验）。"""
    if exc.code in _HEARTBEAT_NOT_FOUND_CODES:
        status = 404
    elif exc.code in _HEARTBEAT_CONFLICT_CODES:
        status = 409
    else:
        status = 400
    return HTTPException(status_code=status, detail={"code": exc.code, "message": exc.message})


def _parse_api_time(value: str) -> datetime:
    """解析 ISO 8601 预约时间；无时区按 UTC 处理，非法格式抛 HeartbeatError。"""
    raw = (value or "").strip()
    if not raw:
        raise HeartbeatError("invalid_next_check_at", "next_check_at must not be empty")
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise HeartbeatError(
            "invalid_next_check_at", f"next_check_at must be ISO 8601: {value!r}"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_heartbeat_budget(raw: dict[str, Any] | None) -> HeartbeatBudget:
    try:
        return HeartbeatBudget(**(raw or {}))
    except ValidationError as exc:
        raise HeartbeatError("invalid_budget", str(exc)) from exc


def _parse_heartbeat_notification(raw: dict[str, Any] | None) -> HeartbeatNotificationPref:
    try:
        return HeartbeatNotificationPref(**(raw or {}))
    except ValidationError as exc:
        raise HeartbeatError("invalid_notification", str(exc)) from exc


class HeartbeatModeParseError(ValueError):
    """调度模式/策略/归属字面量非法。"""


def _heartbeat_enum(enum_type: Any, value: Any, *, field: str) -> Any:
    if isinstance(value, enum_type):
        return value
    try:
        return enum_type(value)
    except ValueError as exc:
        allowed = ", ".join(item.value for item in enum_type)
        raise HeartbeatModeParseError(f"{field} must be one of: {allowed}") from exc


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
        self.broker: Any = ApprovalBroker()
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
        self.admin_pair_codes: dict[str, float] = {}

    def issue_admin_pair_code(self, ttl_s: float = 60.0) -> str:
        """换发一次性配对码：只有持管理凭据的本机调用方能拿到。"""
        self._prune_admin_pair_codes()
        code = secrets.token_urlsafe(24)
        self.admin_pair_codes[code] = time.monotonic() + ttl_s
        return code

    def consume_admin_pair_code(self, code: str) -> bool:
        """配对码一次性核销；不存在或已过期返回 False。"""
        self._prune_admin_pair_codes()
        expiry = self.admin_pair_codes.pop(code, None)
        return expiry is not None

    def _prune_admin_pair_codes(self) -> None:
        now = time.monotonic()
        for code, expiry in list(self.admin_pair_codes.items()):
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
        return self.create_locks.setdefault(session_id, asyncio.Lock())


def create_app(
    settings: Settings | None = None,
    *,
    runtime: Runtime | None = None,
    control_token: str | None = None,
    request_stop: Callable[[], None] | None = None,
) -> FastAPI:
    """创建 HTTP 应用。

    `control_token` / `request_stop` 只由独立后端入口传入：前者启用唯一一个
    本机控制面停止端点（仍要求回环请求 + 令牌），后者把"停止"接到 uvicorn 的
    `should_exit`。测试与嵌入式调用不传，控制端点不存在。
    """
    state = AppState(settings or Settings.load())

    # FIX-02：管理面凭据。独立后端形态复用 control_token（与 /control/stop 同源，
    # 已写入数据目录 backend.json，该文件在工作区之外，普通工作区读文件工具拿不到）；
    # 嵌入式/测试形态不传 control_token，这里生成一次性随机值，不写盘、不打日志。
    # 两条传递通道：header `x-ua-control-token`（脚本/桌面）与 HttpOnly cookie
    # `ua_admin`（浏览器）。cookie 只由 `/api/admin/session` 显式换票写入，
    # 前端不持有明文凭据（R07）。
    admin_token = control_token or secrets.token_urlsafe(32)
    state.admin_token = admin_token

    def _require_admin(request: Request) -> None:
        """管理面守卫：本机回环 + 管理凭据（header 或 HttpOnly cookie 二选一）。

        认证失败一律 403，不静默降级到"无凭据放行"。凭据本身不出现在响应体、
        日志与模型上下文；cookie 只由 `/api/admin/session` 显式换票或桌面配对写入，
        静态导航与普通资源读取一律不再自动授予管理权（R07）。
        """
        _require_loopback_client(request)
        presented = request.headers.get("x-ua-control-token") or request.cookies.get("ua_admin", "")
        if not presented or not hmac.compare_digest(presented, admin_token):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "ADMIN_TOKEN_INVALID",
                    "message": "管理操作需要本机回环请求与有效管理凭据",
                },
            )

    _ADMIN = [Depends(_require_admin)]

    def _require_admin_session(request: Request) -> None:
        """高权限会话守卫：可信管理凭据优先，兼容既有本机来源会话。

        独立后端注入了 `control_token`（真实桌面/服务形态），这里与 `_require_admin`
        完全等价，浏览器必须持有 `/api/admin/session` 换发的 cookie；嵌入式/测试形态
        没有对外控制凭据，退回原有的回环 + Origin/Referer 校验，避免打断既有调用方
        （R07 的"保留来源校验但要求可信会话"）。错误凭据一律 403，不静默放行。
        """
        _require_loopback_client(request)
        presented = request.headers.get("x-ua-control-token") or request.cookies.get("ua_admin", "")
        if presented:
            if not hmac.compare_digest(presented, admin_token):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "ADMIN_TOKEN_INVALID",
                        "message": "管理操作需要本机回环请求与有效管理凭据",
                    },
                )
            return
        if control_token is None:
            _require_trusted_origin(request)
            return
        raise HTTPException(
            status_code=403,
            detail={
                "code": "ADMIN_TOKEN_INVALID",
                "message": "管理操作需要本机回环请求与有效管理凭据",
            },
        )

    # 状态修改类高权限端点：在 admin 会话之外再叠一层 Origin/Referer CSRF 防护。
    _ADMIN_SESSION = [Depends(_require_admin_session)]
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
            from universal_agent.platform.infrastructure.notifications.contracts import (
                DeliveryState,
                NoticeAction,
                NoticePriority,
                NoticeRequest,
                NoticeSource,
                NoticeType,
                build_dedupe_key,
            )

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
            # 5) 仅对明确未执行的调用注入续跑指令；证据水位排除等待审批那次旧调用。
            baseline_seq = _log.next_seq
            lines = ["上一步操作已获用户批准，请继续执行原任务。", f"操作：{record.tool}"]
            if task_id is not None:
                lines[0] = f"统一任务 {task_id}：上一步操作已获批准，请继续完成原任务。"
            if record.tool_call_id:
                lines.append(f"原工具调用标识：{record.tool_call_id}")
            agent.send("\n".join(lines), source=DRIVER_INBOX_SOURCE, task_id=task_id)
            await agent.run_turn()
        # 6) 续跑后核验：凭据消费不等于执行成功；没有真实 tool/result 就不标 EXECUTED。
        for intent in remaining:
            current = rt.authorization.get_resume(intent.id)
            if current is None or current.status is not ResumeStatus.PENDING:
                continue
            evidence = resume_execution_evidence(
                _log.events, since_seq=baseline_seq, tool_call_id=intent.tool_call_id
            )
            if evidence is None:
                continue
            await rt.authorization.mark_resume(intent.id, ResumeStatus.EXECUTED, reason=evidence)
            await _notify_executed(intent, evidence)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # 统一生命周期：装配 Runtime → 登记启用的后台组件 → 一次性启动。
        # 任何一步失败都要把已创建的 Runtime 收干净（事件循环/连接/存储句柄不泄漏）。
        rt = runtime or await Runtime.create(state.settings)
        state.runtime = rt

        # FE 产品接口层：把 Runtime 通知总线上的事件记进有界进程内历史（不落盘），
        # 供 /notices/history 回看；统一通知服务的持久化存储仍是唯一事实源。
        async def _record_notice(payload_: Any) -> None:
            data = payload_.model_dump(mode="json") if isinstance(payload_, BaseModel) else payload_
            if isinstance(data, dict):
                state.notice_history.add(EVENT_NOTICE, data)

        unsubscribe_notice = rt.notice_bus.on(EVENT_NOTICE, _record_notice)
        # 统一审批事实源替换进程内临时 broker：重启后待审批事项仍可查询与答复。
        state.broker = rt.approvals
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
                state.notice_history.add(
                    event_type,
                    {
                        "session_id": record.session_id,
                        "tool": record.tool,
                        "tool_call_id": record.tool_call_id,
                        "approval_id": record.tool_call_id,
                        "danger": str(record.danger),
                        "must_confirm": bool(record.must_confirm),
                        "approved": kind == "approved",
                        "by": "user" if kind != "rejected" else "timeout",
                    },
                )

        rt.approvals._on_approval_event = _approval_event_with_history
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
        except BaseException:
            unsubscribe_notice()
            state.driver = None
            state.runtime = None
            with contextlib.suppress(Exception):
                await rt.close()
            raise
        try:
            yield
        finally:
            unsubscribe_notice()
            # 统一关闭：Runtime.close 先停生命周期（先拒收新任务，再事件生产 → 任务执行），
            # 再释放执行器/MCP/存储等资源。关闭期间后台驱动不会再开新轮次。
            try:
                await rt.close()
            finally:
                state.driver = None
                state.runtime = None

    api = FastAPI(title="Universal Agent", version="0.1.0", lifespan=lifespan)
    api.state.admin_token = admin_token  # 仅供可信本地装配/测试读取，不进响应体/日志

    def get_runtime() -> Runtime:
        if state.runtime is None:  # pragma: no cover - lifespan 保证
            raise HTTPException(status_code=503, detail="runtime not ready")
        return state.runtime

    def get_heartbeat() -> Any:
        heartbeat = getattr(get_runtime(), "heartbeat", None)
        if heartbeat is None:
            raise HTTPException(
                status_code=503,
                detail={"code": "heartbeat_unavailable", "message": "heartbeat is not configured"},
            )
        return heartbeat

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
            presented = request.headers.get("x-ua-control-token", "")
            if not hmac.compare_digest(presented, control_token):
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
    ) -> Response:
        """唯一可信管理初始化入口：回环 + 控制凭据，或一次性配对码。

        - 默认（脚本/直连客户端）：`x-ua-control-token` 显式换发 HttpOnly cookie。
        - `?pair=1`（桌面启动器）：同上鉴权后只发一次性配对码，长期 token 不进 URL。
        - `?code=<一次性码>`（浏览器导航）：核销配对码、下发 cookie 并 302 回首页。
          静态导航与普通资源读取都不再自动授予管理权（R07）。
        """
        _require_loopback_client(request)
        if code is not None:
            if not state.consume_admin_pair_code(code):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "code": "ADMIN_PAIR_INVALID",
                        "message": "配对码无效或已过期，请从桌面入口重新配对",
                    },
                )
            response: Response = RedirectResponse("/", status_code=302)
            _set_admin_cookie(response, admin_token, request)
            return response
        presented = request.headers.get("x-ua-control-token", "")
        if not presented or not hmac.compare_digest(presented, admin_token):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "ADMIN_TOKEN_INVALID",
                    "message": "管理会话初始化需要本机回环请求与有效控制凭据",
                },
            )
        if pair:
            return JSONResponse(
                {"status": "ok", "code": state.issue_admin_pair_code(), "expires_in": 60}
            )
        response = JSONResponse({"status": "ok"})
        _set_admin_cookie(response, admin_token, request)
        return response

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
    async def get_settings_effective() -> dict[str, Any]:
        """脱敏有效配置诊断（策略/档位，无完整路径/密钥/Cookie/原始环境）。

        接线点：具体字段由 config.py 的 `Settings.diagnostic_view()` 提供；该函数
        缺席时只回 `available=false`，不回退到会泄露信息的 `settings_with_budget`。
        """
        return settings_diagnostic_view(get_runtime())

    @api.patch("/settings", dependencies=_ADMIN_WITH_ORIGIN)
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
                    raise HTTPException(status_code=409, detail=result.get("reason", "mcp toggle failed"))
                return result
            return runtime.set_world_enabled(name, payload.enabled)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            # 缺配置导致这一组装不起来：409 而不是 400——请求本身没问题，是环境不满足。
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @api.get("/sessions")
    async def list_sessions() -> list[dict[str, Any]]:
        metas = await get_runtime().list_sessions()
        return [meta.model_dump(mode="json") for meta in metas]

    @api.post("/sessions", dependencies=[Depends(_require_trusted_origin)])
    async def create_session(payload: NewSession) -> dict[str, Any]:
        rt = get_runtime()
        if payload.personal and payload.workspace_root:
            raise HTTPException(
                status_code=400,
                detail="个人会话不能绑定项目工作区；请创建项目会话并显式选择工作区",
            )
        candidate: Path | None = None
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
            candidate = rt.execution.workspace.root
        if candidate is not None and candidate != rt.execution.workspace.root:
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
        log = await rt.new_session(
            title=payload.title,
            personal=payload.personal,
            cwd=candidate or rt.execution.workspace.root,
        )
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
        def _assert_workspace(log: Any) -> None:
            """项目会话的工作区必须等于当前执行根，避免静默串写另一个项目。"""
            meta = getattr(log, "meta", None)
            if getattr(meta, "personal", False):
                return
            raw = getattr(meta, "cwd", None)
            if not raw:
                return
            expected = Path(raw).expanduser().resolve()
            current = rt.execution.workspace.root
            if expected != current:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "WORKSPACE_MISMATCH",
                        "message": "会话绑定的工作区与当前工作区不一致，请先切回原工作区",
                        "session_workspace": str(expected),
                        "current_workspace": str(current),
                    },
                )

        cached = state.residents.get(session_id)
        if cached is not None:
            _assert_workspace(cached[0])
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
                _assert_workspace(log)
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
            _assert_workspace(log)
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

    _ATTACHMENT_ID_RE = re.compile(r"^(?:att|view)-[0-9a-f]{16}$")

    def _prepare_attachments(
        rt: Runtime, session_id: str, refs: list[AttachmentRef]
    ) -> tuple[str, tuple[ImageBlock, ...]]:
        """把已上传的附件引用变成「注入文本 + 图片块」。

        安全：id 白名单正则 + 磁盘上重新定位 + 父目录断言，调用方给的路径一律
        不采信。注入文本告诉 agent 文件的工作区路径与文本旁路，让它用现成的
        `read_file` 按需读取；图片转成 `ImageBlock` 走既有多模态链路。
        """
        if not refs:
            return "", ()
        from universal_agent.extensions.capabilities.attachments import ChatAttachmentStore

        settings = getattr(rt, "settings", None)
        workspace = getattr(settings, "workspace", None)
        attachments_dir = getattr(settings, "attachments_dir", None)
        if workspace is None or attachments_dir is None:
            raise HTTPException(status_code=503, detail="attachments 未配置")
        store = ChatAttachmentStore(attachments_dir, workspace)
        root = store.root

        lines: list[str] = [
            "用户随消息附带了以下文件（已保存到工作区）。请用 read_file 读取需要的路径来分析；"
            "图片已作为附图附上，可直接查看。",
        ]
        images: list[ImageBlock] = []
        seen: set[str] = set()
        for ref in refs:
            aid = ref.attachment_id
            if not _ATTACHMENT_ID_RE.match(aid) or aid in seen:
                raise HTTPException(status_code=400, detail=f"非法或重复的附件标识：{aid}")
            seen.add(aid)
            matches = [p for p in root.glob(f"{aid}.*") if p.is_file()]
            # 一个 id 可能有主文件 + .txt 旁路。旁路固定是 `{aid}.txt`；
            # 注意纯文本 .txt 附件的**主文件本身**就是 `{aid}.txt`——此时它就是唯一匹配，
            # 不能把它当旁路滤掉（否则误报"附件不存在"）。
            primary = next((p for p in matches if p.name != f"{aid}.txt"), None) or next(
                (p for p in matches if p.name == f"{aid}.txt"), None
            )
            if primary is None:
                raise HTTPException(status_code=404, detail=f"附件不存在：{aid}")
            if primary.resolve().parent != root:
                raise HTTPException(status_code=400, detail=f"附件路径越界：{aid}")
            label = ref.name or primary.name
            rel = primary.resolve().relative_to(workspace.resolve()).as_posix()
            is_image = primary.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
            if is_image:
                lines.append(f"- 图片「{label}」：工作区路径 `{rel}`（已作为附图附上，可直接看图）")
                images.append(
                    ImageBlock(
                        media_type=ref.mime or "image/jpeg",
                        url=primary.resolve().as_uri(),
                    )
                )
            else:
                # 文档类给文本旁路优先；纯文本类主文件就是可读文本，直接用自己。
                sidecar = root / f"{aid}.txt"
                has_sidecar = sidecar.is_file() and sidecar.resolve() != primary.resolve()
                read_path = (
                    sidecar.resolve().relative_to(workspace.resolve()).as_posix()
                    if has_sidecar
                    else rel
                )
                lines.append(
                    f"- 文件「{label}」：原文 `{rel}`；建议读取 `{read_path}`"
                    + ("（已从二进制抽取的文本）" if has_sidecar else "")
                )
        return "\n".join(lines), tuple(images)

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
                log, agent = await _resident(
                    rt, session_id, permission=payload.permission, max_steps=payload.max_steps
                )
                command = commands.parse(payload.text)
                if command is not None:
                    # 非流式端点也认命令：脚本与 CLI 用它，不该只有界面能用。
                    return await _run_command(log, command)
                inject, images = _prepare_attachments(rt, session_id, payload.attachments)
                combined = f"{inject}\n\n{payload.text}" if inject else payload.text
                state.runners[session_id] = agent
                try:
                    agent.send(combined, images=images)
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

        bus = TypedEventBus()

        async def run_turn() -> Any:
            async with lock:
                state.interactive_sessions.add(session_id)
                try:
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
                    inject, images = _prepare_attachments(rt, session_id, payload.attachments)
                    combined = f"{inject}\n\n{payload.text}" if inject else payload.text
                    state.runners[session_id] = agent
                    try:
                        agent.send(combined, images=images)
                        return await agent.run_turn()
                    finally:
                        state.runners.pop(session_id, None)
                finally:
                    state.interactive_sessions.discard(session_id)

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
                            # P1-11：连接断开 ≠ 用户取消。turn 生命周期与 SSE 连接解耦：
                            # 这里只停止向这条已断的连接推帧，让 run_turn 在后台继续跑完，
                            # 事件照常落盘。用户刷新/切网后可用 after_seq 补洞续收；
                            # 真正的"停止生成"走显式取消 API（agent.cancel），不走断线。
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

    @api.get("/sessions/{session_id}/approvals", dependencies=_ADMIN)
    async def pending_approvals(session_id: str) -> list[dict[str, Any]]:
        # 兼容产品接口层：返回完整元信息（arguments 脱敏 / rememberable / 时间戳），
        # 同时保留后端 id/risk/task_id 供授权管理与审计使用。
        payloads: list[dict[str, Any]] = list(state.broker.pending_payloads(session_id))
        records = state.broker.pending(session_id)
        for payload, item in zip(payloads, records, strict=False):
            payload["id"] = item.id
            payload["risk"] = item.risk.value
            payload["task_id"] = item.task_id
        return payloads

    @api.post("/sessions/{session_id}/approvals/{call_id}", dependencies=_ADMIN)
    async def decide(session_id: str, call_id: str, payload: ApprovalDecision) -> JSONResponse:
        record = state.broker.get(call_id)
        if record is None:
            record = state.broker.service.find_pending_by_call(call_id)
        if record is None or record.session_id != session_id:
            raise HTTPException(status_code=404, detail="no pending approval with that id")
        resolved = await state.broker.resolve(
            record.id,
            approved=payload.approved,
            actor="user",
            scope=payload.scope,
            note=payload.note,
            version=payload.version,
        )
        if not resolved:
            raise HTTPException(409, detail="approval is no longer valid")
        return JSONResponse({"resolved": True, "approval_id": record.id})

    # —— 统一授权管理（FIX-02：本机回环 + 管理凭据；不是跨设备身份鉴权）——

    @api.get("/authz", dependencies=_ADMIN)
    async def authz_snapshot() -> dict[str, Any]:
        return cast(dict[str, Any], state.broker.snapshot())

    @api.get("/authz/grants", dependencies=_ADMIN)
    async def list_grants() -> list[dict[str, Any]]:
        return [item.model_dump(mode="json") for item in state.broker.service.list_grants()]

    @api.post("/authz/grants", dependencies=_ADMIN)
    async def create_grant(payload: GrantCreate) -> dict[str, Any]:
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
    async def update_grant(grant_id: str, payload: GrantUpdate) -> dict[str, Any]:
        changes = {key: value for key, value in payload.model_dump().items() if value is not None}
        try:
            grant = await state.broker.service.update_grant(grant_id, **changes)
        except KeyError as exc:
            raise HTTPException(404, detail="unknown grant") from exc
        except ValueError as exc:
            raise HTTPException(400, detail=str(exc)) from exc
        return cast(dict[str, Any], grant.model_dump(mode="json"))

    @api.post("/authz/grants/{grant_id}/revoke", dependencies=_ADMIN)
    async def revoke_grant(grant_id: str) -> dict[str, Any]:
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
    async def list_approvals() -> list[dict[str, Any]]:
        return [item.model_dump(mode="json") for item in state.broker.pending()]

    @api.post("/authz/approvals/{approval_id}/decide", dependencies=_ADMIN)
    async def decide_approval(approval_id: str, payload: ApprovalDecision) -> JSONResponse:
        resolved = await state.broker.resolve(
            approval_id,
            approved=payload.approved,
            actor="user",
            scope=payload.scope,
            note=payload.note,
            version=payload.version,
        )
        if not resolved:
            raise HTTPException(409, detail="approval is no longer valid")
        return JSONResponse({"resolved": True, "approval_id": approval_id})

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

    # —— TASK-09 统一通知中心（用户侧查询/反馈；管理配置走 _ADMIN）——

    def _notifier() -> Any:
        notifier = getattr(get_runtime(), "notifications", None)
        if notifier is None:
            raise HTTPException(status_code=503, detail="notification service unavailable")
        return notifier

    @api.get("/notifications")
    async def list_notifications(
        source: str | None = None,
        type: str | None = None,
        priority_min: int | None = None,
    ) -> list[dict[str, Any]]:
        """查询通知历史（多端可同步查询同一份持久化状态）。"""
        from universal_agent.platform.infrastructure.notifications.contracts import NoticePriority

        pmin = NoticePriority(priority_min) if priority_min is not None else None
        notes = _notifier().list_notifications(source=source, type_=type, priority_min=pmin)
        return [n.model_dump(mode="json") for n in notes]

    @api.get("/notifications/stream")
    async def notification_stream(request: Request) -> StreamingResponse:
        """统一通知实时流：复用 notice_bus + SSE 机制，与既有 /notices 并行不互相计数。"""
        rt = get_runtime()

        async def generator() -> AsyncIterator[bytes]:
            queue: asyncio.Queue[str] = asyncio.Queue()

            async def forward(payload_: Any) -> None:
                data = (
                    payload_.model_dump(mode="json")
                    if isinstance(payload_, BaseModel)
                    else payload_
                )
                frame = json.dumps(
                    {"type": EVENT_NOTIFICATION, "data": data}, ensure_ascii=False, default=str
                )
                await queue.put(f"data: {frame}\n\n")

            unsubscribe = rt.notice_bus.on(EVENT_NOTIFICATION, forward)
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
                unsubscribe()

        return StreamingResponse(generator(), media_type="text/event-stream")

    @api.get("/notifications/{note_id}")
    async def get_notification(note_id: str) -> dict[str, Any]:
        note = _notifier().get_notification(note_id)
        if note is None:
            raise HTTPException(status_code=404, detail="notification not found")
        return cast(dict[str, Any], note.model_dump(mode="json"))

    @api.post("/notifications/{note_id}/feedback")
    async def notification_feedback(
        note_id: str, payload: NoticeFeedbackRequest
    ) -> dict[str, bool]:
        """用户反馈/交互动作：只记录意图，业务变更回原系统执行，不绕过权限。"""
        try:
            action = NoticeAction(payload.action)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid notice action") from exc
        ok = _notifier().feedback(note_id, action, payload.payload)
        if not ok:
            raise HTTPException(status_code=404, detail="notification not found or no-op")
        return {"ok": True}

    @api.post("/notifications/{note_id}/resend", dependencies=_ADMIN)
    async def notification_resend(note_id: str) -> dict[str, bool]:
        """手动重发失败通知（管理操作）。"""
        ok = await _notifier().retry_failed(note_id)
        if not ok:
            raise HTTPException(status_code=409, detail="notification not resendable")
        return {"ok": True}

    @api.post("/notifications/tick", dependencies=_ADMIN)
    async def notification_tick() -> dict[str, int]:
        """手动触发一次通知维护（正常由既有 UnifiedScheduler 周期调用）。"""
        return cast(dict[str, int], await _notifier().tick())

    @api.get("/notifications/config", dependencies=_ADMIN)
    async def notification_config() -> dict[str, Any]:
        notifier = _notifier()
        return {
            "preferences": notifier.preferences().model_dump(mode="json"),
            "channels": [c.model_dump(mode="json") for c in notifier.list_channels()],
        }

    @api.patch("/notifications/config", dependencies=_ADMIN)
    async def update_notification_config(payload: NoticePreferencesRequest) -> dict[str, Any]:
        from universal_agent.platform.infrastructure.notifications.store import (
            NotificationPreferences,
        )

        notifier = _notifier()
        current = notifier.preferences().model_dump()
        updates = payload.model_dump(exclude_none=True)
        merged = {**current, **updates}
        prefs = NotificationPreferences.model_validate(merged)
        notifier.set_preferences(prefs)
        return {"ok": True, "preferences": prefs.model_dump(mode="json")}

    @api.post("/notifications/channels/{name}/toggle", dependencies=_ADMIN)
    async def toggle_notification_channel(name: str, enabled: bool = True) -> dict[str, bool]:
        ok = _notifier().enable_channel(name, enabled)
        if not ok:
            raise HTTPException(status_code=404, detail="channel not registered")
        return {"ok": True}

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
        # TASK-04：会话锁统一到 runtime.session_locks。这里**刻意不删**共享锁条目：
        # 上面的 locked() 检查与 store.delete() 之间有 await，期间可能有新 turn 占用该锁；
        # 若此刻 pop，新 turn 持有的旧 Lock 与后续新建的 Lock 会并存，反而破坏互斥。
        # 一个未使用的空 Lock 只是常量级内存，远小于双锁带来的状态覆盖风险。
        return {"deleted": True}

    # —— 心跳长期关注任务管理（TASK-06）：稳定后端 API，前后端解耦，本期不做管理前端 ——
    # 与既有敏感控制面一致：管理接口只接受本机回环请求（本部署无身份鉴权；回环限制不等于鉴权）。
    _HEARTBEAT_LOOPBACK = [Depends(_require_loopback_client)]

    @api.get("/heartbeat/status", dependencies=_HEARTBEAT_LOOPBACK)
    async def heartbeat_status() -> dict[str, Any]:
        """心跳运行状态：开关、配置、任务计数、在途检查数。"""
        return cast(dict[str, Any], get_heartbeat().status())

    @api.get("/heartbeat/tasks", dependencies=_HEARTBEAT_LOOPBACK)
    async def heartbeat_list_tasks(status: str | None = None) -> list[dict[str, Any]]:
        """任务列表（含调度、授权范围、预算消耗、最近历史与修改记录）。"""
        hb = get_heartbeat()
        items: list[dict[str, Any]] = []
        for task in hb.list_tasks():
            if status is not None and task.status.value != status:
                continue
            detail = hb.describe_task(task.task_id)
            if detail is not None:
                items.append(cast(dict[str, Any], detail))
        return items

    @api.post("/heartbeat/tasks", status_code=201, dependencies=_HEARTBEAT_LOOPBACK)
    async def heartbeat_create_task(payload: HeartbeatTaskCreate) -> dict[str, Any]:
        """用户创建长期关注任务：目标/授权方向/调度模式/预算/通知偏好。"""
        hb = get_heartbeat()
        try:
            mode = (
                _heartbeat_enum(HeartbeatScheduleMode, payload.schedule_mode, field="schedule_mode")
                if payload.schedule_mode is not None
                else HeartbeatScheduleMode.AGENT
            )
            policy = (
                _heartbeat_enum(ResourcePolicy, payload.resource_policy, field="resource_policy")
                if payload.resource_policy is not None
                else None
            )
            budget = _parse_heartbeat_budget(payload.budget) if payload.budget is not None else None
            notification = (
                _parse_heartbeat_notification(payload.notification)
                if payload.notification is not None
                else None
            )
            next_at = _parse_api_time(payload.next_check_at) if payload.next_check_at else None
            task = await hb.create_task(
                title=payload.title,
                objective=payload.objective,
                exploration_directions=payload.exploration_directions,
                authorization_ref=payload.authorization_ref,
                scope=payload.scope,
                schedule_mode=mode,
                interval_seconds=payload.interval_seconds,
                next_check_at=next_at,
                resource_policy=policy,
                priority=payload.priority,
                budget=budget,
                notification=notification,
                actor="user",
            )
        except HeartbeatError as exc:
            raise _heartbeat_http_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail={"code": "invalid_request", "message": str(exc)}
            ) from exc
        # 用户明确创建的长期关注任务同时登记为统一任务，后续暂停/取消/恢复共享同一控制面。
        unified, _created = get_runtime().unified_tasks.ensure_triggered(
            f"u-{task.task_id}",
            TaskSource.SCHEDULE,
            f"heartbeat:{task.task_id}",
            name=task.title,
            objective=task.objective,
            authorization_ref=task.authorization_ref,
            actor=TaskActor.SYSTEM,
        )
        get_runtime().unified_tasks.ensure_heartbeat_link(unified.id, task.task_id)
        return cast(dict[str, Any], hb.describe_task(task.task_id))

    @api.get("/heartbeat/tasks/{task_id}", dependencies=_HEARTBEAT_LOOPBACK)
    async def heartbeat_get_task(task_id: str) -> dict[str, Any]:
        """任务详情：授权范围、调度与归属、上次/下次执行、预算消耗、历史、修改记录。"""
        detail = get_heartbeat().describe_task(task_id)
        if detail is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "task_not_found", "message": f"unknown heartbeat task {task_id!r}"},
            )
        return cast(dict[str, Any], detail)

    @api.patch("/heartbeat/tasks/{task_id}", dependencies=_HEARTBEAT_LOOPBACK)
    async def heartbeat_patch_task(task_id: str, payload: HeartbeatTaskPatch) -> dict[str, Any]:
        """用户修改任务配置或调度时间：用户手动设置优先，Agent 不得覆盖。"""
        hb = get_heartbeat()
        kwargs: dict[str, Any] = {
            "actor": "user",
            "reason": (payload.reason or "user_update")[:200],
        }
        try:
            fields = payload.model_fields_set - {"reason"}
            for name in sorted(fields):
                value = getattr(payload, name)
                if name == "budget":
                    kwargs["budget"] = _parse_heartbeat_budget(value)
                elif name == "notification":
                    kwargs["notification"] = _parse_heartbeat_notification(value)
                elif name == "next_check_at":
                    kwargs["next_check_at"] = (
                        _parse_api_time(value) if isinstance(value, str) else None
                    )
                elif name == "schedule_mode":
                    if value is None:
                        raise HeartbeatError(
                            "invalid_schedule_mode", "schedule_mode cannot be null"
                        )
                    kwargs[name] = _heartbeat_enum(HeartbeatScheduleMode, value, field=name)
                elif name == "resource_policy":
                    kwargs[name] = (
                        None
                        if value is None
                        else _heartbeat_enum(ResourcePolicy, value, field=name)
                    )
                elif name == "schedule_owner":
                    if value is None:
                        raise HeartbeatError(
                            "invalid_schedule_owner", "schedule_owner cannot be null"
                        )
                    kwargs[name] = _heartbeat_enum(ScheduleOwner, value, field=name)
                elif name in ("title", "objective", "priority", "exploration_directions"):
                    if value is None:
                        raise HeartbeatError(f"invalid_{name}", f"{name} cannot be null")
                    kwargs[name] = value
                elif name == "agent_schedule_allowed":
                    if not isinstance(value, bool):
                        raise HeartbeatError(
                            "invalid_agent_schedule_allowed", "agent_schedule_allowed must be bool"
                        )
                    kwargs[name] = value
                elif name in ("interval_seconds", "authorization_ref"):
                    kwargs[name] = value
            task = await hb.update_task(task_id, **kwargs)
        except HeartbeatError as exc:
            raise _heartbeat_http_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail={"code": "invalid_request", "message": str(exc)}
            ) from exc
        return cast(dict[str, Any], hb.describe_task(task.task_id))

    @api.post("/heartbeat/tasks/{task_id}/pause", dependencies=_HEARTBEAT_LOOPBACK)
    async def heartbeat_pause_task(
        task_id: str, payload: HeartbeatAction | None = None
    ) -> dict[str, Any]:
        hb = get_heartbeat()
        reason = ((payload.reason if payload is not None else None) or "user_paused")[:200]
        try:
            task = await hb.pause_task(task_id, actor="user", reason=reason)
        except HeartbeatError as exc:
            raise _heartbeat_http_error(exc) from exc
        unified = get_runtime().unified_tasks.find_by_heartbeat(task_id)
        if unified is not None:
            try:
                get_runtime().unified_tasks.pause(unified.id, actor=TaskActor.USER, reason=reason)
            except TaskManagementError:
                pass
        return cast(dict[str, Any], hb.describe_task(task.task_id))

    @api.post("/heartbeat/tasks/{task_id}/resume", dependencies=_HEARTBEAT_LOOPBACK)
    async def heartbeat_resume_task(
        task_id: str, payload: HeartbeatAction | None = None
    ) -> dict[str, Any]:
        hb = get_heartbeat()
        reason = ((payload.reason if payload is not None else None) or "user_resumed")[:200]
        try:
            task = await hb.resume_task(task_id, actor="user", reason=reason)
        except HeartbeatError as exc:
            raise _heartbeat_http_error(exc) from exc
        unified = get_runtime().unified_tasks.find_by_heartbeat(task_id)
        if unified is not None:
            try:
                get_runtime().unified_tasks.resume(unified.id, actor=TaskActor.USER)
            except TaskManagementError:
                pass
        return cast(dict[str, Any], hb.describe_task(task.task_id))

    @api.post("/heartbeat/tasks/{task_id}/cancel", dependencies=_HEARTBEAT_LOOPBACK)
    async def heartbeat_cancel_task(
        task_id: str, payload: HeartbeatAction | None = None
    ) -> dict[str, Any]:
        hb = get_heartbeat()
        reason = ((payload.reason if payload is not None else None) or "user_cancelled")[:200]
        try:
            task = await hb.cancel_task(task_id, actor="user", reason=reason)
        except HeartbeatError as exc:
            raise _heartbeat_http_error(exc) from exc
        unified = get_runtime().unified_tasks.find_by_heartbeat(task_id)
        if unified is not None:
            get_runtime().unified_tasks.cancel(unified.id, actor=TaskActor.USER, reason=reason)
        await get_runtime().approvals.cancel_for_task_settlement(
            unified.id if unified is not None else task_id,
            reason,
            actor="user",
            subagent_runs=getattr(get_runtime(), "subagent_runs", None),
        )
        return cast(dict[str, Any], hb.describe_task(task.task_id))

    @api.post("/heartbeat/tasks/{task_id}/run-now", dependencies=_HEARTBEAT_LOOPBACK)
    async def heartbeat_run_now(task_id: str) -> dict[str, Any]:
        """立即执行一次检查（仍受预算/并发/授权门禁，不改变既定下一次调度）。"""
        hb = get_heartbeat()
        try:
            record = await hb.run_now(task_id, actor="user")
        except HeartbeatError as exc:
            raise _heartbeat_http_error(exc) from exc
        return {
            "check": record.model_dump(mode="json"),
            "task": hb.describe_task(task_id),
        }

    @api.post("/heartbeat/tasks/{task_id}/autonomy", dependencies=_HEARTBEAT_LOOPBACK)
    async def heartbeat_set_autonomy(task_id: str, payload: HeartbeatAutonomy) -> dict[str, Any]:
        """开关该任务的 Agent 自主调度（关闭后 Agent 不能自主预约下一次检查）。"""
        hb = get_heartbeat()
        reason = (
            payload.reason
            or ("user_enable_autonomy" if payload.enabled else "user_disable_autonomy")
        )[:200]
        try:
            task = await hb.update_task(
                task_id,
                agent_schedule_allowed=payload.enabled,
                actor="user",
                reason=reason,
            )
        except HeartbeatError as exc:
            raise _heartbeat_http_error(exc) from exc
        return cast(dict[str, Any], hb.describe_task(task.task_id))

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
                detail="home world 未启用（UA_HOME_WORLD 需为 mock/mqtt/ha 之一）",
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

    # —— 统一任务管理接口 ——
    # 用户/设备侧的可查询、可修改、可关闭入口。所有写操作都要求回环调用；
    # 这不是身份鉴权（本部署没有登录体系），只是降低误暴露面。

    def _task_error(exc: TaskManagementError) -> HTTPException:
        conflict = {
            "TASK_EXISTS",
            "TASK_STALE",
            "TASK_CONFLICT",
            "TASK_FORBIDDEN",
            "TASK_ARCHIVED",
            "TASK_CANCELLED",
            # CLOSE-03：提案已被替换/处理/过期——需要用户重新查看最新提案。
            "TASK_PROPOSAL_SUPERSEDED",
            "TASK_NO_PROPOSAL",
        }
        return HTTPException(
            status_code=409 if exc.code in conflict else 400,
            detail={"code": exc.code, "message": exc.message},
        )

    @api.get("/tasks")
    async def list_unified_tasks(
        request: Request,
        status: UnifiedTaskStatus | None = None,
        category: TaskCategory | None = None,
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        tasks = get_runtime().unified_tasks.list_tasks(status=status, category=category)
        return {"tasks": [task.model_dump(mode="json") for task in tasks]}

    @api.get("/tasks/{task_id}")
    async def get_unified_task(task_id: str, request: Request) -> dict[str, Any]:
        _require_loopback_client(request)
        task = get_runtime().unified_tasks.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail={"code": "TASK_NOT_FOUND"})
        return {"task": task.model_dump(mode="json")}

    @api.get("/tasks/{task_id}/history")
    async def get_unified_task_history(task_id: str, request: Request) -> dict[str, Any]:
        _require_loopback_client(request)
        try:
            history = get_runtime().unified_tasks.history(task_id)
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"history": [entry.model_dump(mode="json") for entry in history]}

    @api.post("/tasks")
    async def create_unified_task(
        payload: CreateUnifiedTaskRequest, request: Request
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        try:
            task = get_runtime().unified_tasks.create(
                payload.task_id,
                payload.name,
                payload.objective,
                description=payload.description,
                category=payload.category,
                priority=payload.priority,
                requirements=payload.requirements,
                constraints=payload.constraints,
                deliverables=payload.deliverables,
                acceptance=payload.conditions,
                authorization_ref=payload.authorization_ref,
                session_id=payload.session_id,
                actor=TaskActor.USER,
            )
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        if payload.session_id:
            # R09：正式任务从主会话继承工作区归属（复用 R03 的幂等绑定），再激活。
            rt = get_runtime()
            log = await _open(rt, payload.session_id)
            workspace = _session_workspace(log, rt)
            if workspace is not None:
                try:
                    rt.unified_tasks.bind_task_workspace(task.id, workspace)
                except (AttributeError, TypeError):  # 兼容旧 service 桩
                    pass
            # 用户明确启动：程序完成激活与主会话绑定，模型不必再调管理接口。
            rt.unified_tasks.activate_for_session(task.id, payload.session_id)
        return {"task": task.model_dump(mode="json")}

    @api.patch("/tasks/{task_id}/brief", dependencies=_ADMIN_SESSION)
    async def amend_unified_task(
        task_id: str, payload: AmendUnifiedTaskRequest, request: Request
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        try:
            task = get_runtime().unified_tasks.amend_brief(
                task_id,
                objective=payload.objective,
                requirements=payload.requirements,
                constraints=payload.constraints,
                deliverables=payload.deliverables,
                acceptance=payload.conditions,
                expected_revision=payload.expected_revision,
                reason=payload.reason,
                confirm_token=payload.confirm_token,
                actor=TaskActor.USER,
            )
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"task": task.model_dump(mode="json")}

    @api.post("/tasks/{task_id}/brief-change/confirm", dependencies=_ADMIN_SESSION)
    async def confirm_unified_task_brief_change(
        task_id: str, payload: BriefChangeDecisionRequest, request: Request
    ) -> dict[str, Any]:
        """FIX-05：用户在界面上确认模型的任务要求变更提案。

        CLOSE-03：请求必须携带**页面展示时**的提案指纹（proposal_hash）；与当前
        存储提案不一致（后台已生成新提案/提案已被处理/基于过期版本）→ 409
        TASK_PROPOSAL_SUPERSEDED / TASK_NO_PROPOSAL，不修改任务要求，前端提示
        刷新。服务层在 amend_brief 内再次绑定校验（并发确认也只会生效一次，
        不会重复提升版本）。确认令牌不出现在请求里，仍由服务层从已存提案取用。
        """
        _require_loopback_client(request)
        service = get_runtime().unified_tasks
        task = service.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail={"code": "TASK_NOT_FOUND"})
        proposal = task.brief_change_proposal
        if not isinstance(proposal, dict) or not proposal:
            raise HTTPException(
                status_code=409,
                detail={"code": "TASK_NO_PROPOSAL", "message": "no pending brief change proposal"},
            )
        if str(proposal.get("proposal_hash") or "") != payload.proposal_hash:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "TASK_PROPOSAL_SUPERSEDED",
                    "message": "proposal changed; refresh and review the latest one",
                },
            )
        patch = proposal.get("patch")
        if not isinstance(patch, dict) or not patch:
            raise HTTPException(
                status_code=409,
                detail={"code": "TASK_PROPOSAL_TAMPERED", "message": "proposal has no patch"},
            )
        conditions = (
            [AcceptanceCondition.model_validate(item) for item in patch["acceptance"]]
            if isinstance(patch.get("acceptance"), list)
            else None
        )
        try:
            updated = service.amend_brief(
                task_id,
                objective=patch.get("objective"),
                requirements=patch.get("requirements"),
                constraints=patch.get("constraints"),
                deliverables=patch.get("deliverables"),
                acceptance=conditions,
                confirm_token=str(proposal.get("confirm_token") or ""),
                source_seq=proposal.get("source_event_seq"),
                expected_proposal_hash=payload.proposal_hash,
                reason=(
                    payload.reason
                    or f"confirmed via task center: {proposal.get('reason', '')}"
                )[:200],
                actor=TaskActor.USER,
            )
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"task": updated.model_dump(mode="json")}

    @api.post("/tasks/{task_id}/brief-change/reject", dependencies=_ADMIN_SESSION)
    async def reject_unified_task_brief_change(
        task_id: str, payload: BriefChangeDecisionRequest, request: Request
    ) -> dict[str, Any]:
        """FIX-05：用户拒绝提案——保留原任务要求，正确结束提案状态。

        CLOSE-03：与确认遵循同一版本一致性规则——携带页面展示的提案指纹，
        与当前存储不一致时 409，不误拒新提案。
        """
        _require_loopback_client(request)
        try:
            task = get_runtime().unified_tasks.reject_brief_change(
                task_id,
                actor=TaskActor.USER,
                reason=payload.reason,
                expected_proposal_hash=payload.proposal_hash,
            )
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"task": task.model_dump(mode="json")}

    @api.post("/tasks/{task_id}/plan")
    async def set_unified_task_plan(
        task_id: str, payload: UnifiedTaskPlanRequest, request: Request
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        try:
            task = get_runtime().unified_tasks.set_plan(
                task_id, payload.steps, mode=payload.mode, actor=TaskActor.USER
            )
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"task": task.model_dump(mode="json")}

    @api.get("/tasks/{task_id}/ready")
    async def ready_unified_task_steps(task_id: str, request: Request) -> dict[str, Any]:
        _require_loopback_client(request)
        try:
            steps = get_runtime().unified_tasks.ready_steps(task_id)
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"steps": [step.model_dump(mode="json") for step in steps]}

    @api.post("/tasks/{task_id}/control/{action}")
    async def control_unified_task(
        task_id: str, action: str, payload: UnifiedTaskControlRequest, request: Request
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        service = get_runtime().unified_tasks
        try:
            if action == "pause":
                task = service.pause(task_id, actor=TaskActor.USER, reason=payload.reason)
            elif action == "resume":
                task = service.resume(task_id, actor=TaskActor.USER)
            elif action == "cancel":
                cancel_reason = (payload.reason or "user cancelled")[:200]
                task = service.cancel(task_id, actor=TaskActor.USER, reason=cancel_reason)
                # B5：任务取消同时撤回审批/grant/token/resume，并级联子代理登记处。
                settlement = await get_runtime().approvals.cancel_for_task_settlement(
                    task_id,
                    cancel_reason,
                    actor="user",
                    subagent_runs=getattr(get_runtime(), "subagent_runs", None),
                )
            elif action == "archive":
                task = service.archive(task_id, actor=TaskActor.USER)
            else:
                raise HTTPException(status_code=404, detail="unknown task control action")
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        response = {"task": task.model_dump(mode="json")}
        if action == "cancel":
            response["cancellation"] = settlement
        return response

    @api.post("/tasks/{task_id}/autonomy")
    async def set_unified_task_autonomy(
        task_id: str, payload: UnifiedTaskAutonomyRequest, request: Request
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        try:
            task = get_runtime().unified_tasks.set_autonomy(
                task_id,
                enabled=payload.enabled,
                direction=payload.direction,
                max_rounds=payload.max_rounds,
                actor=TaskActor.USER,
            )
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"task": task.model_dump(mode="json")}

    @api.post("/tasks/{task_id}/verify", dependencies=_ADMIN_SESSION)
    async def verify_unified_task(
        task_id: str, payload: UnifiedTaskVerifyRequest, request: Request
    ) -> dict[str, Any]:
        _require_loopback_client(request)
        verification = TaskVerification(
            verified=payload.verified,
            reason=payload.reason,
            evidence=tuple(payload.evidence),
            source=TaskActor.USER,
        )
        try:
            task = get_runtime().unified_tasks.complete(task_id, verification, actor=TaskActor.USER)
        except TaskManagementError as exc:
            raise _task_error(exc) from exc
        return {"task": task.model_dump(mode="json")}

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
    register_memory_routes(api, deps)
    # 后端已实现 /tasks 与 /heartbeat/*（统一任务/生命周期管理），前端镜像版本仅保留其余能力。
    register_task_routes(api, deps)
    register_ops_routes(api, deps, exclude_prefixes=("/heartbeat",))
    register_llm_trace_routes(api, deps, _require_admin)
    _mount_ui(api, state.settings.ui_dir, admin_token)

    return api


def _mount_ui(api: FastAPI, ui_dir: Path | None, admin_token: str = "") -> None:
    """把前端构建产物挂进来。未构建时静默跳过——API 不该因为缺页面而不可用。

    catch-all 必须在所有 API 路由注册之后添加，否则它会把 `/sessions` 也吃掉。
    R07：管理 cookie **只由** `/api/admin/session` 显式换票（回环 + 控制凭据，
    或一次性配对码）下发。首页文档导航、静态资源、任意 dist 文件读取一律不再
    set_cookie，普通浏览器打开页面不再自动获得管理权。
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
    def spa(full_path: str, request: Request) -> FileResponse:
        candidate = ui_dir / full_path
        # 只允许命中 dist 内的真实文件，避免用 `../` 读出构建目录之外的东西。
        if (
            full_path
            and candidate.is_file()
            and candidate.resolve().is_relative_to(ui_dir.resolve())
        ):
            # 静态资源：不携带任何管理 cookie（D9）。
            return FileResponse(candidate)
        # 首页文档导航不再下发管理 cookie：管理会话必须显式换票
        # （桌面启动器走 `/api/admin/session?pair=1` + `?code=...`）。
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


def _set_admin_cookie(response: Response, token: str, request: Request) -> None:
    """只在可信初始化入口下发管理 cookie。

    HttpOnly + SameSite=strict 保持不变；Secure 只在 https 请求下设置——本机 http
    部署若加 Secure，浏览器不会存，前端管理请求会全部 403。
    """
    response.set_cookie(
        "ua_admin",
        token,
        httponly=True,
        samesite="strict",
        path="/",
        secure=(request.url.scheme == "https"),
    )


def _is_app_document_request(request: Request) -> bool:
    """是否浏览器对应用首页的顶层文档导航（可信初始化），而非静态资源读取。

    静态资源请求（js/css/img/favicon/任意 dist 文件）的 `Accept` 不含 text/html，
    `Sec-Fetch-Dest` 也不是 document——它们不再自动获得管理 cookie，堵住 D9。
    """
    if "text/html" not in request.headers.get("accept", ""):
        return False
    dest = request.headers.get("sec-fetch-dest")
    if dest is not None and dest != "document":
        return False
    mode = request.headers.get("sec-fetch-mode")
    if mode is not None and mode != "navigate":
        return False
    client = request.client
    return client is not None and _is_loopback_host(client.host)


def _require_trusted_origin(request: Request) -> None:
    """状态修改端点的 CSRF 守卫：带浏览器来源头时必须是回环来源；无来源头放行。

    服务只绑定回环地址，CLI/脚本/TestClient 不发送 Origin/Referer，因此"无头放行"
    不会打断既有合法路径；跨站表单/fetch 带来的 `Origin: https://evil` 会被挡住。
    这是 D3/D9 的取舍端点：直接要求 admin 会让现有浏览器前端与回环脚本拿到 403，
    故这里用来源头校验替代；审批 / llm-trace 等真正敏感面仍走 `_require_admin`。
    """
    raw = request.headers.get("origin") or request.headers.get("referer")
    if not raw:
        return
    try:
        host = urlparse(raw).hostname or ""
    except ValueError:
        host = ""
    if not _is_loopback_host(host):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "UNTRUSTED_ORIGIN",
                "message": "状态修改请求必须来自本机回环来源（Origin/Referer）",
            },
        )


def _workspace_occupants(state: Any) -> list[dict[str, str]]:
    """返回阻止工作区切换的在途占用者（会话/任务）；空列表表示空闲。

    只认"正在跑"的信号：交互 turn、锁持有、运行中的常驻 Agent、后台驱动在途项。
    空闲常驻 Agent 不算占用——它们会在 `switch_workspace` 后的 `_drop_idle_residents`
    里被丢弃并按新装配重建。
    """
    occupants: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(sid: str, reason: str) -> None:
        if sid not in seen:
            seen.add(sid)
            occupants.append({"session_id": sid, "reason": reason})

    for sid in sorted(getattr(state, "interactive_sessions", ()) or ()):
        add(sid, "interactive-turn")
    for sid in sorted(getattr(state, "stale", ()) or ()):
        add(sid, "pending-turn")
    for sid in sorted(getattr(state, "runners", {}) or {}):
        add(sid, "active-agent")
    for sid, cached in (getattr(state, "residents", {}) or {}).items():
        try:
            if cached[1].status is AgentStatus.RUNNING:
                add(sid, "running-resident")
        except Exception:  # pragma: no cover - 缓存结构异常按占用处理，保守拒绝
            add(sid, "resident-unknown")
    runtime = getattr(state, "runtime", None)
    lock_maps = [getattr(state, "locks", {}) or {}]
    if runtime is not None:
        lock_maps.append(getattr(runtime, "session_locks", {}) or {})
    for lock_map in lock_maps:
        for sid, lock in lock_map.items():
            try:
                if lock.locked():
                    add(sid, "session-lock")
            except Exception:  # pragma: no cover
                pass
    driver = getattr(state, "driver", None)
    if driver is not None:
        for sid in getattr(driver, "inflight", ()) or ():
            add(str(sid), "background-task")
    return occupants


def _session_workspace(log: Any, runtime: Runtime) -> Path | None:
    meta = getattr(log, "meta", None)
    cwd = getattr(meta, "cwd", None)
    if cwd:
        return Path(cwd)
    workspace = getattr(getattr(runtime, "settings", None), "workspace", None)
    return Path(workspace) if workspace else None


async def _tool_state_view(rt: Runtime, session_id: str | None) -> list[dict[str, Any]]:
    """`/tools` 的六态投影：全部来自注册表 / MCP server / llm_trace / 会话事件。

    不新增模型请求；trace 未开启或没有会话范围时，declared/invoked 如实给
    registry 投影或 unknown，不按 danger/source 猜。
    """
    definitions: dict[str, Any] = {}
    for definition in rt.tools.catalog():
        definitions.setdefault(sanitize_tool_name(definition.name), definition)
    for group in rt.worlds.values():
        for definition in getattr(group, "definitions", ()) or ():
            definitions.setdefault(sanitize_tool_name(definition.name), definition)
    for record in getattr(rt, "_mcp_records", {}).values():
        for definition in getattr(record, "definitions", ()) or ():
            definitions.setdefault(sanitize_tool_name(definition.name), definition)

    registered = set(rt.tools.names)
    mcp_names: set[str] = set()
    mcp_states: dict[str, str] = {}
    for record in getattr(rt, "_mcp_records", {}).values():
        client = getattr(record, "client", None)
        state = str(client.state()) if client is not None else "stopped"
        for group_name, group in rt.worlds.items():
            if group_name == getattr(record, "world_name", None):
                for name in group.tool_names():
                    mcp_names.add(name)
                    mcp_states[name] = state
        for definition in getattr(record, "definitions", ()) or ():
            name = sanitize_tool_name(definition.name)
            mcp_names.add(name)
            mcp_states[name] = state

    declared: dict[str, int] = {}
    trace = getattr(rt, "llm_trace_store", None)
    records_fn = getattr(trace, "_records", None)
    if callable(records_fn):
        for row in records_fn()[-200:]:
            if session_id and row.get("session_id") != session_id:
                continue
            for tool in ((row.get("request") or {}).get("tools") or ()):
                if not isinstance(tool, dict):
                    continue
                name = (tool.get("function") or {}).get("name") or tool.get("name")
                if name:
                    key = sanitize_tool_name(str(name))
                    declared[key] = declared.get(key, 0) + 1

    calls: dict[str, int] = {}
    results: dict[str, int] = {}
    if session_id:
        try:
            log = await rt.open_session(session_id)
        except (FileNotFoundError, SessionError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        for event in log.events:
            if event.type not in (SessionEventType.TOOL_CALL, SessionEventType.TOOL_RESULT):
                continue
            data = event.data or {}
            name = data.get("name")
            if not name and isinstance(data.get("message"), dict):
                name = data["message"].get("name")
            if not name:
                continue
            key = sanitize_tool_name(str(name))
            if event.type == SessionEventType.TOOL_CALL:
                calls[key] = calls.get(key, 0) + 1
            else:
                results[key] = results.get(key, 0) + 1

    rows: list[dict[str, Any]] = []
    for name in sorted(definitions):
        definition = definitions[name]
        is_external = bool(getattr(definition, "requires_external_authorization", False)) or str(
            getattr(definition, "source", "") or ""
        ).lower().startswith(("mcp", "connector"))
        in_registry = name in registered
        allowed = in_registry and (not is_external or rt.external_tools_enabled)
        if name in mcp_names:
            record = next(
                (r for r in getattr(rt, "_mcp_records", {}).values() if name in {
                    sanitize_tool_name(d.name) for d in getattr(r, "definitions", ()) or ()
                }),
                None,
            )
            allowed = in_registry and bool(record is not None and getattr(record, "enabled", False))
        rows.append(
            {
                "name": name,
                "danger": str(getattr(definition, "danger", "read")),
                "description": str(getattr(definition, "description", "") or ""),
                "source": str(getattr(definition, "source", "unknown") or "unknown"),
                "installed": True,
                "allowed": bool(allowed),
                "started": mcp_states.get(name, "n/a") if name in mcp_names else "n/a",
                "discoverable": in_registry,
                "declared": declared.get(name, 0) if declared else in_registry,
                "invoked": (
                    f"{calls.get(name, 0)}/{results.get(name, 0)}"
                    if session_id
                    else "unknown"
                ),
            }
        )
    return rows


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
