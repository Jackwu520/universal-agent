"""Runtime 的支撑职责（R1-09 内部拆分）：启动对账、外部能力开关、turn 依赖装配、spawner 工厂与 shell/vision/MCP 装载辅助。

bootstrap 按任务书只保留 Runtime 创建、对象构造注入、功能域装配与生命周期组织（application.py 的 create/__init__/agent）；本模块承接与装配正交的运行期支撑实现，方法体逐字搬移，Runtime(RuntimeSupport) 组合后公开接口不变。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import SecretStr

from universal_agent.agent.loop import (
    Agent,
    AgentConfig,
    TurnResult,
)
from universal_agent.bootstrap.question_wiring import QuestionBroker
from universal_agent.bootstrap.task_batch_wiring import ownership_block
from universal_agent.config.settings import (
    Settings,
)
from universal_agent.context.profiles import (
    resolve,
    select,
)
from universal_agent.experience.watch import (
    ExtractHook,
    ExtractSpawn,
    ExtractTask,
)
from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.cancel import (
    CancelToken,
)
from universal_agent.kernel.errors import (
    AgentError,
    ConfigError,
)
from universal_agent.kernel.task import (
    PlanMode,
    PlanStep,
    PlanStepStatus,
    TaskActor,
    TaskSource,
    TaskVerification,
    UnifiedTaskStatus,
)
from universal_agent.mcp.client import (
    ImageSink,
    McpServerSpec,
    check_mcp_dependencies,
    load_mcp_server,
)
from universal_agent.model.openai_compat import (
    OpenAiCompatAdapter,
    OpenAiCompatConfig,
)
from universal_agent.model.retry import RetryPolicy
from universal_agent.model.types import JsonValue
from universal_agent.proactive.contracts import (
    DecisionClaim,
    DecisionClaimStatus,
)
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    Approver,
    DangerLevel,
    Decision,
    DecisionKind,
    PermissionGrant,
    PermissionMode,
    Policy,
    narrow_permission,
    task_operation_block_reason,
)
from universal_agent.security.policy import UnifiedAuthorizationPolicy, to_decision
from universal_agent.session.log import SessionLog
from universal_agent.session.projection import plan_mode_of
from universal_agent.session.repair import (
    UncertainCallTracker,
    call_signature,
)
from universal_agent.session.store import SessionMeta
from universal_agent.subagent.tools import (
    SubagentRequest,
    SubagentResult,
    SubagentSpawner,
)
from universal_agent.task.tools.plan_mode import (
    PLAN_MODE_BLOCK_MESSAGE,
    tool_allowed_in_plan_mode,
)
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import (
    ToolRegistry,
    sanitize_tool_name,
)
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolImage,
)
from universal_agent.world.mobile.resources.attachments import AttachmentStore
from universal_agent.world.mobile.resources.vision import OpenAiVisionLocator

if TYPE_CHECKING:
    from universal_agent.agent.runtime_config import AgentConfig
    from universal_agent.bootstrap.application import _McpServerRecord
    from universal_agent.bootstrap.task_batch_wiring import TaskBatchService
    from universal_agent.bootstrap.worktree_wiring import WorktreeManager
    from universal_agent.heartbeat.service import HeartbeatService
    from universal_agent.kernel.clock import Clock
    from universal_agent.mcp.client import ImageSink, McpStdioClient
    from universal_agent.memory.scope import MemoryScope
    from universal_agent.memory.store import MemoryStore
    from universal_agent.model.prompt import ContextSource
    from universal_agent.model.registry import LlmRegistry, ModelSelection
    from universal_agent.orchestration import OrchestrationStore
    from universal_agent.proactive.service import ProactiveEngine
    from universal_agent.scheduler.contracts import TriggerRecord
    from universal_agent.scheduler.engine import UnifiedScheduler
    from universal_agent.scheduler.reminders import ReminderScheduler
    from universal_agent.security.env_store import EnvVarStore
    from universal_agent.security.permission import (
        Approver,
        PermissionGrant,
        PermissionMode,
    )
    from universal_agent.security.service import AuthorizationService
    from universal_agent.session.store import JsonlStore
    from universal_agent.skill.skill import SkillRegistry
    from universal_agent.subagent.runs import SubagentRunRegistry
    from universal_agent.task.service import UnifiedTaskService
    from universal_agent.tool.execution.local import LocalExecution
    from universal_agent.tool.registry import ToolRegistry
    from universal_agent.tool.spill import SpillStore
    from universal_agent.voice.service import VoiceService
    from universal_agent.world.browser.runtime import BrowserRuntime
    from universal_agent.world.desktop.controller import DesktopControl
    from universal_agent.world.generation.service import GenerationService

_LOGGER = logging.getLogger(__name__)


_SHELL_FAMILY = ("shell", "shell_output", "shell_kill")

# Windows 本机保留逐次确认写入；Linux 的隔离任务副本和人工写回未接通，禁止直写。
_SCHEDULED_LOCAL_WRITES = os.name == "nt"
_SCHEDULED_FILE_TOOLS = frozenset({"write_file", "edit_file"})


# 心跳检查回合的两个控制面工具：由 HeartbeatService 自行按最新任务状态校验并返回
# 稳定错误码（如 config_version_mismatch），有效性守卫不重复拦截它们。
_HEARTBEAT_CONTROL_TOOLS = frozenset({"heartbeat_report", "heartbeat_schedule"})

# P1-C2 文件所有权隔离：编排批次子代理（`_batch_owns[session]` 非空）的非 READ 工具白名单。
# 只有写文件三件套由 `_finalize_admission` 的 `ownership_block` 做参数级路径校验；
# 其余非 READ 工具（shell / exec_argv / delete_path / apply_change / revert_change /
# task / session_send 等）一律在 `_validity_guard` 拒绝。`task_batch_report` 是批次
# 子代理的**唯一上报通道**：它不写工作区（只往 data_dir/task_batches 记录上报），
# 且 handler 校验调用者必须是绑定该批次的活动子会话——放行它不放松任何文件写入边界。
_OWNED_ALLOWED_WRITE_TOOLS: frozenset[str] = frozenset(
    {"write_file", "edit_file", "propose_patch", "task_batch_report"}
)


# MCP 热禁用时给在途 tools/call 的有界收敛窗口。超时后仍会 close()，由 client
# 取消未完成请求并终止子进程——不让一个不听话的 server 把管理操作永久挂住。
MCP_DRAIN_TIMEOUT_S = 5.0


class _PrecheckAuthorizationPolicy(UnifiedAuthorizationPolicy):
    """R06：check_async 只做只读预判，额度留到 handler 前的 finalize_admission。

    `UnifiedAuthorizationPolicy.check_async` 调用 `service.decide()`（默认消费），
    而 `Policy` 不允许改文件；这里在装配层覆盖一个方法即可，不改任何公开签名，
    也不影响直接调用 `service.decide()` 的既有调用方。预判直接复用基类 `peek`
    的唯一实现（同一个只读 `peek_decide` 参数拼装与 `to_decision` 转换），不再
    重复一份参数拼装/决策转换逻辑。
    """

    def __init__(
        self,
        service: Any,
        *,
        session_id: str,
        base: Policy,
        task_id: str | None,
        subject: str,
        operation_guard: Callable[[str, Mapping[str, Any], DangerLevel], str | None],
    ) -> None:
        super().__init__(
            service, session_id=session_id, base=base, task_id=task_id, subject=subject
        )
        self._operation_guard = operation_guard

    def operation_block_reason(
        self, tool: str, arguments: Mapping[str, Any], danger: DangerLevel
    ) -> str | None:
        return self._operation_guard(tool, arguments, danger)

    def peek(self, tool: str, arguments: dict[str, Any], danger: DangerLevel) -> Decision:
        reason = self.operation_block_reason(tool, arguments, danger)
        if reason is not None:
            return Decision(
                kind=DecisionKind.DENY,
                reason=reason,
                rule="task-operation-scope",
                task_id=self._task_id,
            )
        return super().peek(tool, arguments, danger)

    async def check_async(
        self, tool: str, arguments: dict[str, Any], danger: DangerLevel
    ) -> Decision:
        return self.peek(tool, arguments, danger)


def _replay_guard_for(
    log: SessionLog,
) -> Callable[[str, dict[str, JsonValue]], str | None]:
    """结果未知（TOOL_OUTCOME_UNKNOWN）的旧调用：同签名重试必须经用户明确批准。

    只读当前 `log.events` 推导（不另存账本），因此进程被杀重启后结论不变；
    同一签名之后拿到明确结果（已执行的成功/业务失败）即自动解除。

    增量消费新增事件（`UncertainCallTracker`）：旧实现每次非只读工具调用都全量
    扫描整份日志（O(N) × 调用次数），长会话会明显拖慢每步工具调用（P3-01）。
    """
    tracker = UncertainCallTracker()

    def check(name: str, arguments: dict[str, JsonValue]) -> str | None:
        uncertain = tracker.update(log.events)
        if not uncertain:
            return None
        if call_signature(name, arguments) not in uncertain:
            return None
        return (
            f"该调用与之前一次结果未知（TOOL_OUTCOME_UNKNOWN）的 {name} 调用完全相同："
            "必须先核实外部实际状态，并由用户明确批准后才能重试"
        )

    return check


class _SessionPlanMode:
    """`plan_mode` 服务（P1-B）：状态完全来自会话事件的 `plan/mode` 投影。

    写路径只有 `set_enabled`：落一条 `plan/mode` 事件并 flush，重启/重放后
    `plan_mode_of` 推出同一个开关；失败时异常向上抛（工具层报错，不静默改状态）。
    """

    def __init__(self, log: SessionLog) -> None:
        self._log = log

    def enabled(self) -> bool:
        return plan_mode_of(self._log.events)

    async def set_enabled(self, enabled: bool) -> bool:
        self._log.plan_mode(enabled=enabled, source="model")
        await self._log.flush()
        return plan_mode_of(self._log.events)


class _SubmitPlan:
    """`submit_plan` 服务（P1-B）：批准后把计划写入活动任务 DAG 并退出规划模式。

    工具层已由执行器完成 R4 审批（`submit_plan` 静态 `danger=DESTRUCTIVE`）；
    本服务只负责落地。`set_plan` 校验/持久化失败时返回 `ok=False` 且**不退出**
    规划模式，让模型修正计划后重试；没有活动任务时不写 DAG，但仍退出规划模式。
    """

    def __init__(self, log: SessionLog, unified_tasks: UnifiedTaskService) -> None:
        self._log = log
        self._unified_tasks = unified_tasks

    async def submit(
        self, *, session_id: str, summary: str, steps: list[dict[str, Any]]
    ) -> dict[str, Any]:
        plan_steps: list[PlanStep] = []
        for raw in steps:
            item: Any = raw
            if not isinstance(item, Mapping):
                return {"ok": False, "error": "steps 的每一项必须是对象", "plan_mode": True}
            plan_steps.append(
                PlanStep(
                    id=str(item.get("id", "")),
                    title=str(item.get("title", "")),
                    depends_on=tuple(str(dep) for dep in (item.get("depends_on") or ())),
                )
            )
        if any(step.depends_on for step in plan_steps):
            mode = PlanMode.DAG
        elif len(plan_steps) == 1:
            mode = PlanMode.DIRECT
        else:
            mode = PlanMode.LIGHTWEIGHT
        task = self._unified_tasks.current_for_session(session_id)
        task_id: str | None = None
        if task is not None and task.status.value in ("active", "blocked"):
            try:
                written = self._unified_tasks.set_plan(
                    task.id,
                    plan_steps,
                    mode=mode,
                    actor=TaskActor.MODEL,
                    reason="submit_plan approved",
                )
            except Exception as exc:  # TaskManagementError / 持久化异常：保持规划模式
                return {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "plan_mode": True,
                }
            task_id = getattr(written, "id", None) or task.id
        # 只有计划落地（或本就没有活动任务可写）后才退出规划模式：写事件 + flush。
        self._log.plan_mode(enabled=False, source="approved")
        await self._log.flush()
        return {
            "ok": True,
            "task_id": task_id,
            "steps": len(plan_steps),
            "plan_mode": False,
            "summary": summary[:500],
        }


@dataclass(slots=True)
class WorldGroup:
    """一组可以整体开关的工具（手机 / 家居 / 以后的世界）。

    为什么需要它：`build_*_tools()` 装完就把 definitions 丢掉了，想再收起来就没有
    依据。留一份引用是"运行时开关"唯一的成本。

    开关只影响**模型看不看得到**（注册表内容），不碰后台连接：adb 是每条命令现连，
    MQTT 的客户端线程与 HA 的 HTTP 会话都不该因为一次点击就断掉——断了重连失败的
    处理，比重连本身复杂得多。所以 `detail` 必须把"接的是什么"说清楚，别让用户
    以为关掉就等于断电。
    """

    name: str
    label: str
    detail: str
    definitions: tuple[ToolDefinition, ...]
    enabled: bool = True
    # 这组能不能装起来。False = 缺少必要配置（例如手机没配 `UA_MOBILE_SERIAL`），
    # 此时 `definitions` 为空，前端把开关置灰并显示 `detail` 里的原因。
    # 有它才不会出现"按钮能点、点了没反应"——那是比报错更糟的一种失败。
    available: bool = True

    def tool_names(self) -> tuple[str, ...]:
        return tuple(sanitize_tool_name(d.name) for d in self.definitions)


def _dependency_detail(deps: Sequence[str]) -> str:
    """MCP 依赖缺失文案：启动与热切换共用。"""
    return "缺少依赖：" + "；".join(deps)


def _mcp_started_detail(count: int) -> str:
    """MCP 启动成功文案：启动与热切换共用。"""
    return f"{count} 个外部工具（进程 + JSON-RPC，已启动）"


def _mcp_group(name: str, detail: str, *, available: bool = False) -> WorldGroup:
    """MCP server 组的默认（未启动）形态：无工具、开关关闭、默认不可用。"""
    return WorldGroup(
        name=name,
        label=f"MCP · {name.removeprefix('mcp:')}",
        detail=detail,
        definitions=(),
        enabled=False,
        available=available,
    )


def _set_group_state(
    group: WorldGroup,
    *,
    detail: str,
    enabled: bool,
    available: bool,
    definitions: tuple[ToolDefinition, ...] = (),
) -> None:
    """统一改写 MCP 组状态：启动与热切换共用，避免字段遗漏与文案漂移。"""
    group.detail = detail
    group.definitions = definitions
    group.enabled = enabled
    group.available = available


def _require_shell_family(profile: str, selected: Sequence[str]) -> None:
    """`shell` 进了裁剪结果，就必须带上 `shell_output` / `shell_kill`。

    漏掉的后果不是"少一个工具"，而是：模型超时被转后台，却既读不到输出也杀不掉进程，
    于是它**退回重跑**——正是 C0 要消灭的那个行为。而现象是"模型一直在重跑同一条命令"，
    离 profile 的 glob 写错很远。宁可启动就失败（与上面"没选中任何工具"同一条理由）。
    """
    if "shell" not in selected:
        return
    missing = [name for name in _SHELL_FAMILY if name not in selected]
    if missing:
        raise ValueError(
            f"profile {profile!r} 选了 shell 却漏掉 {missing}：转入后台的命令将无法读取输出或终止。"
        )


class _RelayApprover:
    """把子代理的审批请求转发到父会话。

    审批 UI 是按会话轮询的（`GET /sessions/{id}/approvals`）。子代理有自己的 session_id，
    原样交给 broker 的话，前端在父会话看不到任何弹窗——子代理会一直等到 300s 超时被拒，
    而用户只看到"任务卡住了"。

    保留真实发起会话；父会话只是代收。工具号可能重用，决定与等待均按审批记录 id。
    """

    def __init__(self, inner: Approver, parent_session: str) -> None:
        self._inner = inner
        self._parent = parent_session

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        return await self._inner.approve(
            request.model_copy(
                update={
                    "session_id": self._parent,
                    "source_session_id": request.source_session_id or request.session_id,
                    "source_member": "内置子代理（父会话代收）",
                }
            )
        )


async def _run_child(agent: Agent) -> TurnResult | None:
    """跑完子代理的一个 turn，并保证它在父被硬取消时仍有收尾的机会。

    父取消时，工具执行器的看门狗会直接 `task.cancel()` 打断这个协程。子代理自己
    已经通过 `CancelToken` 的父子级联收到通知，只要让它跑完最后几步，就会正常写下
    `turn/end{aborted}`；被硬切断则会留下一条半开的 turn——而恢复逻辑要靠 turn/end
    判断那一轮到底结束没有。

    所以这里 shield + uncancel：先吸收这次取消，再等子协程自己收敛，最后把取消继续往上抛。
    等待设上限，避免子代理卡在一个不检查取消的调用上（比如网关不响应）时永远等下去。
    """
    inner = asyncio.ensure_future(agent.run_turn())
    try:
        return await asyncio.shield(inner)
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None:
            # 3.11+：撤销一次取消计数，否则下面任何 await 都会立刻再抛。
            current.uncancel()
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(asyncio.shield(inner), timeout=10)
        raise


def _error_message(error: dict[str, Any] | None) -> str | None:
    if not error:
        return None
    message = error.get("message")
    code = error.get("code")
    if isinstance(message, str) and message:
        return f"{code}: {message}" if code else message
    return str(code) if code else None


def _build_vision_locator(settings: Settings) -> OpenAiVisionLocator | None:
    """三项配置齐备才造视觉定位器，缺任何一项就返回 None（`mobile_locate` 随之不注册）。

    不在这里探活：视觉端点不可达不该让 Agent 起不来——它是可选兜底，不是主链路。
    真调不通时 `mobile_locate` 会如实报错，比启动时"悄悄不装"更容易查。
    """
    if not (
        settings.mobile_vision_base_url
        and settings.mobile_vision_api_key
        and settings.mobile_vision_model
    ):
        _LOGGER.info("mobile vision: 未配齐 UA_MOBILE_VISION_*，不注册 mobile_locate")
        return None
    extra_body = (
        {"reasoning_effort": settings.mobile_vision_reasoning_effort}
        if settings.mobile_vision_reasoning_effort
        else {}
    )
    adapter = OpenAiCompatAdapter(
        OpenAiCompatConfig(
            base_url=settings.mobile_vision_base_url,
            api_key=SecretStr(settings.mobile_vision_api_key),
            include_usage=False,
            timeout=120.0,
            # 会话黏性头：opencode 网关缺了直接 400 MissingSessionID。定位器的 `LlmRequest`
            # 自带一个固定 session_id，所以这里配了头名就一定会被带上。
            session_header=settings.mobile_vision_session_header or None,
            extra_body=extra_body,
        )
    )
    return OpenAiVisionLocator(
        adapter,
        settings.mobile_vision_model,
        max_tokens=settings.mobile_vision_max_tokens,
        enumerate_max_tokens=settings.mobile_vision_enumerate_max_tokens,
    )


def _load_world_state(data_dir: Path) -> dict[str, bool]:
    """读用户点过的开关（`<data_dir>/worlds.json`）。

    文件不存在、读不动、内容不是 `{str: bool}`——一律当作"没点过"。这不是宽容，
    而是这份文件的定位：它是**偏好**，不是配置。坏掉的偏好应该退回默认值，
    不该让整个程序起不来（`.env` 才是有权让启动失败的那一份）。
    """
    path = data_dir / "worlds.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): bool(v) for k, v in raw.items()}


def _mcp_startup_gate_reason(
    settings: Settings, spec: McpServerSpec, preference: bool
) -> str | None:
    """两阶段许可的失败原因；None = 允许启动。

    优先级写死在这里：管理员总开关 > server.enabled > worlds.json。后两者都只能
    否决，不能把前一层禁用的 server 重新打开。
    """
    if not settings.allow_external_tools:
        return "管理员总开关关闭（UA_ALLOW_EXTERNAL_TOOLS=false）"
    if not spec.enabled:
        return "server.enabled=false"
    if not preference:
        return "用户偏好关闭（worlds.json）"
    return None


def _load_connectors(path: Path | None) -> list[dict[str, Any]]:
    if path is None or not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("connectors", [])
    if not isinstance(data, list):
        raise ValueError(f"connectors file must contain a list: {path}")
    return [item for item in data if isinstance(item, dict)]


def _load_mcp_servers(path: Path | None) -> list[dict[str, Any]]:
    """读 `UA_MCP_SERVERS_FILE`（默认 `.ua/mcp.json`）。文件不存在 = 没有 server。

    两种顶层形状都接受（裸数组 / `{"servers": [...]}`）：前者便于手写，
    后者便于与 connectors 文件保持一致的风格。**形状错了要报错**，不能当空列表——
    "配置写错了"表现为"模型没有那个能力"，是这个仓库反复踩过的坑。

    两种输入是**宽容**的，因为它们不等于"配错了"：

    - 空文件（含只有空白/换行）：视为没配。删内容比删文件更容易发生。
    - UTF-8 BOM：Windows 记事本存盘默认带 BOM，`json.loads` 会直接
      `Unexpected UTF-8 BOM` —— 让整个 Agent 起不来。用 `utf-8-sig` 读掉它。

    注意这里的宽容只针对"没内容"，语法错误照样抛：那才是真配错了。
    """
    if path is None or not path.exists():
        return []
    text = path.read_text(encoding="utf-8-sig").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        # 报错要能直接指出怎么办。`//` 注释是最常见的一种手滑，而 pydantic/
        # json 的原始信息只会说 "Expecting value"，看不出问题出在注释上。
        raise ValueError(
            f"mcp servers file 不是合法 JSON（{path}:{exc.lineno}:{exc.colno}）：{exc.msg}。"
            'JSON 不支持注释——要写说明请用 "_comment" 字段，不要用 // 或 /* */'
        ) from exc
    if isinstance(data, dict):
        data = data.get("servers", data.get("mcp_servers"))
    if not isinstance(data, list):
        raise ValueError(f"mcp servers file must contain a list under 'servers': {path}")
    return [item for item in data if isinstance(item, dict)]


def _mcp_image_sink(attachments: AttachmentStore) -> ImageSink:
    """MCP 的图片块 → 落盘的 `ToolImage`。

    做两件 `extensions` 做不了的事：知道附件目录在哪，以及知道"给模型看的图要压过"。
    压缩不能省：PhoneMCP 的截图是长边 2560 的 JPEG，一次调用就吃 1.5~2k token，
    而它在上下文里是**每轮重发**的。
    """

    def sink(data: bytes, media_type: str) -> ToolImage:
        ref = attachments.save_image(data, media_type)
        return ToolImage(
            path=str(attachments.absolute(ref)),
            media_type="image/jpeg",
            caption=f"服务端返回的附图（{ref.width}x{ref.height}）",
        )

    return sink


class RuntimeSupport:
    """支撑职责基类：恢复对账、开关与 turn 依赖装配（由 `Runtime` 继承）。

    CLEAN-04：本基类方法体引用的装配属性与组合根方法在 `Runtime.__init__` /
    `Runtime` 上定义（单继承 `Runtime(RuntimeSupport)`）。这里集中声明**类型
    契约**——属性为纯注解、方法为签名声明（运行时全部被子类实现覆盖，MRO
    先命中子类；基类体不会被执行）。签名必须与 `bootstrap/application.py`
    中的实现保持一致。
    """

    # —— 装配属性（Runtime.__init__ 挂载） ——

    settings: Settings
    clock: Clock
    store: JsonlStore
    tools: ToolRegistry
    skills: SkillRegistry
    memory: MemoryStore
    execution: LocalExecution
    spill: SpillStore
    unified_tasks: UnifiedTaskService
    subagent_runs: SubagentRunRegistry
    authorization: AuthorizationService
    # 模型注册表（Runtime 持有；reload_llm 会替换为新实例，经 self.llm 现取）。
    llm: LlmRegistry
    # P2-3 语音 / 外部生成服务：Runtime.create 装配；直接构造 Runtime 的测试为 None。
    voice: VoiceService | None
    generation: GenerationService | None
    # P2-4 内置浏览器（Playwright 可选依赖）：Runtime.create 装配；无 Playwright 时为 None。
    browser: BrowserRuntime | None
    # P2-5 Windows 桌面控制服务：Runtime.create 装配；直接构造 Runtime 的测试为 None。
    desktop_control: DesktopControl | None
    # env 环境变量登记存储：Runtime.create 装配；直接构造 Runtime 的测试为 None。
    env_store: EnvVarStore | None
    reminders: ReminderScheduler | None
    proactive: ProactiveEngine | None
    heartbeat: HeartbeatService | None
    worlds: dict[str, WorldGroup]
    session_locks: dict[str, asyncio.Lock]
    session_noter: Callable[[str, str, str], Awaitable[bool]] | None
    # 会话发送钩子（签名 `async (target_session, text, from_session) -> dict`）。API 宿主
    # 常驻 Agent 时由它注入，在目标会话锁内复用常驻 log/agent；无钩子时走 Runtime 的
    # `session_locks + resume_session + agent(log).run_turn()` 回退。
    session_sender: Callable[[str, str, str], Awaitable[dict[str, Any]]] | None
    scheduled_sender: Callable[[str, str, str, TriggerRecord], Awaitable[dict[str, Any]]] | None
    # 结构化提问（P1-B）：进程内待答问题表；`question_host` 只有交互宿主（API lifespan）
    # 置 True，CLI/测试默认 False → `ask_user` 立即 fail-closed（no_host），不白等。
    questions: QuestionBroker
    question_host: bool
    # 隔离工作区（P1-C1）：快照登记/切换/对比/导出/丢弃；Runtime.create 装配，缺省 None。
    worktrees: WorktreeManager | None
    # 多智能体编排（P1-C2）：记录落 `<data_dir>/task_batches/`，驱动复用统一任务 DAG
    # 与既有子代理 spawner；`Runtime.__init__` 在 unified_tasks 之后立即装配。
    task_batches: TaskBatchService
    # 群聊多智能体编排台账（`<data_dir>/orchestration.db`）：Runtime 与 API 宿主共享同一
    # 实例（`orchestration_*` 工具经服务袋拿它，监督器/HTTP 走同一份事实）。
    orchestration: OrchestrationStore
    # 运行中的子代理 Agent（子会话 id -> Agent）。由 `_make_spawner` 在派发后登记、
    # 结束/异常/取消时清理；`agent_send` 只对这里仍在跑的注入消息（Agent.steer）。
    _live_subagents: dict[str, Agent]
    # 编排批次子会话的文件所有权（子会话 id -> owns glob 元组）：`_make_spawner` 只在
    # `request.owns` 非空时登记（写型批次），finally 清理；未登记的会话（主会话 /
    # 普通 task 委派 / 只读批次）不受所有权限制（只读批次由 READONLY 档位约束）。
    _batch_owns: dict[str, tuple[str, ...]]
    _subagent_write_lock: asyncio.Lock
    _extract_cancel: CancelToken
    _extract_tasks: set[asyncio.Task[object]]
    _mcp_clients: list[McpStdioClient]
    _mcp_records: dict[str, _McpServerRecord]
    _mcp_image_sink: ImageSink | None
    _memory_scope: MemoryScope
    _runtime_closed: bool

    # —— 组合根方法契约（实现在 application.Runtime） ——

    @property
    def external_tools_enabled(self) -> bool:
        """外部工具当前是否准入；管理员配置关闭时恒为 False（Runtime @property）。"""
        raise NotImplementedError

    def mcp_server_status(self, name: str) -> dict[str, Any]:
        raise NotImplementedError

    def selection_for_meta(self, meta: Any) -> ModelSelection | None:
        """会话元数据对应的模型选择（实现在 `Runtime.selection_for_meta`）。"""
        raise NotImplementedError

    async def new_session(
        self,
        *,
        title: str | None = None,
        cwd: str | Path | None = None,
        parent_session: str | None = None,
        readonly: bool = False,
        personal: bool = False,
        model_id: str | None = None,
    ) -> SessionLog:
        raise NotImplementedError

    async def note_session(self, session_id: str, text: str, *, source: str = "reminder") -> bool:
        """往会话追加一条内部注记（`developer/message`）；实现在 `Runtime.note_session`。"""
        raise NotImplementedError

    async def send_session_message(
        self, target_session: str, text: str, *, from_session: str
    ) -> dict[str, Any]:
        """向同工作区另一会话发送一条用户消息并运行一轮；实现在 `Runtime`。"""
        raise NotImplementedError

    async def schedule_root(self, source: str, target: str) -> str | None:
        raise NotImplementedError

    @property
    def scheduler(self) -> UnifiedScheduler | None:
        raise NotImplementedError

    def scheduled_current(self, log: SessionLog, trigger: TriggerRecord) -> bool:
        raise NotImplementedError

    async def _session_meta_exact(self, session_id: str) -> SessionMeta | None:
        """按会话 id 精确匹配 meta；实现在 `Runtime._session_meta_exact`。"""
        raise NotImplementedError

    async def ask_user(
        self, session_id: str, questions: list[dict[str, Any]], timeout_s: float
    ) -> dict[str, Any]:
        """`ask_user` 的问答通道（实现在本基类，`Runtime` 继承即用）。

        没有交互宿主（`question_host=False`，如 CLI/测试）时立即返回 `error="no_host"`
        让工具 fail-closed，不白等到超时；交互宿主则由 `QuestionBroker` 挂起等待，
        前端经 API 提交答案后唤醒；超时/取消都不产生答案。
        """
        if not self.question_host:
            return {"answered": False, "timed_out": False, "error": "no_host"}
        return await self.questions.ask(
            session_id=session_id,
            tool_call_id="",
            questions=questions,
            timeout_s=timeout_s,
        )

    def agent(
        self,
        log: SessionLog,
        *,
        approver: Approver | None = None,
        permission: PermissionMode | None = None,
        bus: TypedEventBus | None = None,
        sources: Sequence[ContextSource] = (),
        config: AgentConfig | None = None,
        cancel: CancelToken | None = None,
        allow_subagents: bool = True,
        profile: str = "default",
        tools: ToolRegistry | None = None,
        max_steps: int | None = None,
        background: bool = False,
        permission_grant: PermissionGrant | None = None,
        subject: str | None = None,
        max_chars_override: int | None = None,
        is_subagent: bool = False,
        orchestration_dispatch: Mapping[str, object] | None = None,
        scheduled: TriggerRecord | None = None,
    ) -> Agent:
        raise NotImplementedError

    def release_agent_control(self, session_id: str, agent: Agent | None = None) -> bool:
        """显式释放某会话的 Agent 取消通道（实现在 `Runtime`，幂等）。"""
        raise NotImplementedError

    def commit_decision_claim_binding(self, trigger_id: str, session_id: str) -> bool:
        raise NotImplementedError

    def _suspend_uncommitted_claim_task(
        self, task_id: str, trigger_id: str, *, reason: str | None = None
    ) -> None:
        raise NotImplementedError

    def _commit_binding_or_suspend(self, task_id: str, trigger_id: str, session_id: str) -> bool:
        raise NotImplementedError

    def _resolve_mcp_record(self, name: str) -> _McpServerRecord:
        raise NotImplementedError

    def _mcp_status_unlocked(self, record: _McpServerRecord) -> dict[str, Any]:
        raise NotImplementedError

    def _detach_mcp_client(self, client: McpStdioClient) -> None:
        raise NotImplementedError

    def _unregister_mcp_tools(self, record: _McpServerRecord) -> None:
        raise NotImplementedError

    def _save_world_state(self) -> None:
        raise NotImplementedError

    @staticmethod
    def _is_external_definition(definition: ToolDefinition) -> bool:
        raise NotImplementedError

    def _external_block_reason(self, definition: ToolDefinition) -> str | None:
        raise NotImplementedError

    def _experience_write_registry(
        self, *, turn: int, kind: str, span: int | None = None
    ) -> ToolRegistry:
        raise NotImplementedError

    async def reconcile_triggered_tasks(self) -> list[dict[str, Any]]:
        """启动时一次性恢复：把中断在"建会话/绑定/提交"之间的认领接续到 BOUND。

        覆盖两个中断点：`task_created_session_unbound` 补建主会话→绑定→提交；
        `session_created_binding_uncommitted` 提交既有绑定。BLOCKED 或决策失效
        的认领保持不动。按 trigger_id 去重、全程幂等；不删任务/用户数据，不新建
        执行循环。只在启动调用一次，不进每轮 turn。
        """
        engine = self.proactive
        if engine is None:
            return []
        now = self.clock.now()

        def _commit_for_reconcile(task_id: str, trigger_id: str, session_id: str) -> bool:
            """恢复路径吞掉提交异常视同失败；_claim_and_ensure 不吞，故留在本方法内。"""
            try:
                return self._commit_binding_or_suspend(task_id, trigger_id, session_id)
            except Exception as exc:
                _LOGGER.warning("reconcile: commit claim for %s failed: %s", trigger_id, exc)
                self._suspend_uncommitted_claim_task(task_id, trigger_id)
                return False

        # 历史 PROCESSED 记录（分流门禁上线前建的任务）没有认领关系：按 trigger
        # 的去重键找回至多一个任务，补一条只读认领用于标记/对账，不删除任何数据。
        known = {claim.trigger_id for claim in engine.store.list_claims()}
        tasks = self.unified_tasks.list_tasks()
        for decision in engine.store.list_decisions():
            if decision.trigger_id in known:
                continue
            trigger = engine.trigger_store.get_trigger(decision.trigger_id)
            if trigger is None:
                continue
            keys = {
                f"{TaskSource.SCHEDULE.value}:{trigger.dedupe_key}",
                f"{TaskSource.SCHEDULE.value}:event:{trigger.dedupe_key}",
            }
            task = next((t for t in tasks if t.links.trigger_key in keys), None)
            if task is None:
                continue
            version = engine.required_version(trigger)
            engine.store.commit_claim(
                DecisionClaim(
                    claim_id=f"claim:{trigger.id}",
                    decision_id=decision.decision_id,
                    trigger_id=trigger.id,
                    task_id=task.id,
                    task_key=str(task.links.trigger_key),
                    required_version=version,
                    status=DecisionClaimStatus.TASK_CREATED,
                    created_at=now,
                    updated_at=now,
                )
            )
            known.add(decision.trigger_id)
        rows: list[dict[str, Any]] = []
        for claim in engine.store.list_claims():
            row: dict[str, Any] = {
                "trigger_id": claim.trigger_id,
                "decision_id": claim.decision_id,
                "task_id": claim.task_id,
                "claim_status": claim.status.value,
                "block_reason": claim.block_reason,
                "required_version": claim.required_version,
            }
            trigger = engine.trigger_store.get_trigger(claim.trigger_id)
            allowed = True
            reason = ""
            if trigger is not None:
                allowed, reason, _ = engine.should_execute(trigger)
                if not allowed and claim.status is not DecisionClaimStatus.BLOCKED:
                    engine.store.update_claim(
                        claim.trigger_id,
                        status=DecisionClaimStatus.BLOCKED,
                        block_reason=reason,
                        at=now,
                    )
                    row["claim_status"] = DecisionClaimStatus.BLOCKED.value
                    row["block_reason"] = reason
            task = self.unified_tasks.get(claim.task_id)
            if task is None:
                row["task_status"] = "missing"
                row["checkpoint"] = "task_missing"
                rows.append(row)
                continue
            row["task_status"] = task.status.value
            session_id = task.links.primary_session_id
            if claim.status is DecisionClaimStatus.BLOCKED or not allowed:
                # BLOCKED / 决策失效：保持认领不动，不建可执行任务。
                # CLOSE-02：决策被撤销/失效后，尚未派发执行过的任务不得保持 ACTIVE
                # 被后台驱动接管——统一裁决暂停；已派发执行过的不打断（入口门禁守）。
                if task.status is UnifiedTaskStatus.ACTIVE and not (
                    self.unified_tasks.has_any_dispatch(claim.task_id)
                ):
                    self._suspend_uncommitted_claim_task(
                        claim.task_id,
                        claim.trigger_id,
                        reason="proactive decision claim blocked; task suspended",
                    )
                    row["task_status"] = UnifiedTaskStatus.PAUSED.value
                row["checkpoint"] = "blocked_no_execution"
                rows.append(row)
                continue
            if session_id is None:
                # task_created_session_unbound：补建会话→绑定→提交，幂等。
                if claim.status is not DecisionClaimStatus.TASK_CREATED:
                    engine.store.update_claim(
                        claim.trigger_id, status=DecisionClaimStatus.TASK_CREATED, at=now
                    )
                    row["claim_status"] = DecisionClaimStatus.TASK_CREATED.value
                row["checkpoint"] = "task_created_session_unbound"
                try:
                    workspace = task.links.workspace or str(self.settings.workspace)
                    session = await self.new_session(title=task.name, cwd=workspace)
                    session_id = str(session.session_id)
                except Exception as exc:  # 单个坏认领不阻断启动；下次启动重试
                    _LOGGER.warning(
                        "reconcile: recover session for %s failed: %s", claim.trigger_id, exc
                    )
                    row["checkpoint"] = "recovery_failed"
                    rows.append(row)
                    continue
                # FIX-04：与正常创建路径同序——先提交认领绑定（证明认领有效），
                # 成功后才激活任务；提交抛出异常视同提交失败（统一裁决暂停），
                # 绝不留下「已 ACTIVE 且绑定会话、但认领未证明」的可接管任务。
                committed = _commit_for_reconcile(claim.task_id, claim.trigger_id, session_id)
                if committed:
                    self.unified_tasks.activate_for_session(claim.task_id, session_id)
                    row["claim_status"] = DecisionClaimStatus.BOUND.value
                    row["checkpoint"] = "recovered_bound"
                else:
                    # CLOSE-02：与正常启动路径同规则——提交失败（含 trigger 缺失、
                    # 决策失效）时任务必须暂停，不留可执行 ACTIVE。
                    row["checkpoint"] = "recovery_blocked"
                rows.append(row)
                continue
            if claim.status is not DecisionClaimStatus.BOUND:
                # session_created_binding_uncommitted：会话已在任务上，只提交绑定。
                row["checkpoint"] = "session_created_binding_uncommitted"
                committed = _commit_for_reconcile(claim.task_id, claim.trigger_id, session_id)
                if committed:
                    row["claim_status"] = DecisionClaimStatus.BOUND.value
                    row["checkpoint"] = "recovered_bound"
                else:
                    # CLOSE-02：同上——提交失败（含抛出异常）不得留下可执行 ACTIVE 任务。
                    row["checkpoint"] = "recovery_blocked"
                rows.append(row)
                continue
            row["checkpoint"] = "bound"
            rows.append(row)
        return rows

    async def set_external_tools_enabled(self, enabled: bool) -> dict[str, Any]:
        """运行期总开关。关：先断准入 → 撤工具 → 排空并关闭 MCP 进程；开：按配置恢复。

        与 `settings.allow_external_tools` 是两个门：管理员配置是上限，本方法不能翻案；
        普通 world 开关也不能绕过本方法重新放行外部工具。单台 MCP 启停失败沿用
        `set_mcp_server_enabled` 的非 required 语义，不让主 Agent 启动失败。
        """
        before = self.external_tools_enabled
        if enabled and not self.settings.allow_external_tools:
            return {
                "ok": False,
                "changed": False,
                "enabled": False,
                "reason": "管理员总开关 UA_ALLOW_EXTERNAL_TOOLS 关闭，不能启用",
            }
        if before == bool(enabled):
            return {"ok": True, "changed": False, "enabled": before}

        if not enabled:
            # 1) 先置门：所有新建执行器的 validity_guard 与 MCP admission_check 立即拒绝。
            self._external_tools_enabled = False
            # 2) 快照外部工具与非 MCP 能力组，供重新打开时按有效配置恢复。
            self._external_tools_suspended = {
                sanitize_tool_name(d.name): d
                for d in self.tools.catalog()
                if self._is_external_definition(d)
            }
            self._external_worlds_suspended = {
                name: group.enabled
                for name, group in self.worlds.items()
                if not name.startswith("mcp:")
                and any(self._is_external_definition(d) for d in group.definitions)
            }
            self._external_mcp_suspended = {
                name: bool(record.enabled)
                for name, record in self._mcp_records.items()
                if record.client is not None or record.enabled
            }
            # 3) 撤销注册表/能力组里的外部工具；MCP 走既有有界热禁用（排空+close）。
            for name in self._external_tools_suspended:
                self.tools.unregister(name)
            for name in self._external_worlds_suspended:
                group = self.worlds.get(name)
                if group is not None:
                    group.enabled = False
            mcp_failures: list[str] = []
            for name, rec in list(self._mcp_records.items()):
                if not (rec.client is not None or rec.enabled):
                    continue
                result = await self.set_mcp_server_enabled(name, False)
                if not result.get("ok", True):
                    mcp_failures.append(f"{name}: {result.get('reason', 'unknown')}")
            self._save_world_state()
            return {
                "ok": True,
                "changed": True,
                "enabled": False,
                "mcp_failures": mcp_failures,
                "suspended_tools": sorted(self._external_tools_suspended),
            }

        # 恢复：先开门，再恢复非 MCP 工具；MCP 逐台按 spec/worlds.json 有效配置重启。
        self._external_tools_enabled = True
        restored: list[str] = []
        for name, definition in self._external_tools_suspended.items():
            self.tools.register(definition, replace=True)
            restored.append(name)
        for world_name, was_enabled in self._external_worlds_suspended.items():
            group = self.worlds.get(world_name)
            if group is not None and was_enabled:
                group.enabled = True
        mcp_failures = []
        failed_mcp: set[str] = set()
        for name, was_enabled in self._external_mcp_suspended.items():
            record = self._mcp_records.get(name)
            if record is None or not was_enabled:
                continue
            if (
                not self.settings.allow_external_tools
                or record.spec is None
                or not record.spec.enabled
            ):
                continue
            try:
                result = await self.set_mcp_server_enabled(name, True)
                if not result.get("ok", True):
                    failed_mcp.add(name)
                    mcp_failures.append(f"{name}: {result.get('reason', 'unknown')}")
            except Exception as exc:  # 单台故障不打断总开关恢复与主 Agent
                failed_mcp.add(name)
                mcp_failures.append(f"{name}: {exc}")
        # 恢复失败的 MCP 不能留下一个"模型看得见但后端没连"的注册表空壳。
        for name in failed_mcp:
            stale = self._mcp_records.get(name)
            if stale is None:
                continue
            for definition in getattr(stale, "definitions", ()) or ():
                self.tools.unregister(sanitize_tool_name(definition.name))
            group = self.worlds.get(stale.world_name)
            if group is not None:
                for tool_name in group.tool_names():
                    self.tools.unregister(tool_name)
        self._external_tools_suspended = {}
        self._external_worlds_suspended = {}
        self._external_mcp_suspended = {}
        self._save_world_state()
        return {
            "ok": True,
            "changed": True,
            "enabled": self.external_tools_enabled,
            "restored_tools": sorted(set(restored)),
            "mcp_failures": mcp_failures,
        }

    async def set_mcp_server_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        """有界热切换一台 MCP server；同一台串行，失败返回带 reason 的状态。

        禁用顺序：撤准入/撤工具 → 有界等在途请求 → close 子进程。启用只创建一份
        client 并登记工具。管理员总开关与 `server.enabled` 不能被本方法翻案。
        """
        record = self._resolve_mcp_record(name)
        before = self.mcp_server_status(record.name)

        def _refuse(reason: str) -> dict[str, Any]:
            return {**before, "ok": False, "changed": False, "reason": reason}

        def _deactivate_group(group: WorldGroup | None, detail: str, *, available: bool) -> None:
            if group is None:
                return
            _set_group_state(
                group, detail=detail, enabled=False, available=available, definitions=()
            )

        if enabled and self._runtime_closed:
            return _refuse("Runtime 已关闭")
        if enabled and not self.settings.allow_external_tools:
            return _refuse("管理员总开关 UA_ALLOW_EXTERNAL_TOOLS 关闭，不能启用")
        if enabled and not self._external_tools_enabled:
            return _refuse("运行期外部工具总开关关闭，不能启用")
        if enabled and record.spec is None:
            return _refuse(record.config_error or "配置错误：无法启用")
        if enabled and record.spec is not None and not record.spec.enabled:
            return _refuse("server.enabled=false，不能启用")

        async with record.lock:
            # A local plugin may have been uninstalled while an enable waited for
            # this lock. Never resurrect an orphan client or bypass a changed gate.
            if enabled and (
                self._mcp_records.get(record.name) is not record
                or self._runtime_closed
                or not self.external_tools_enabled
                or record.spec is None
                or not record.spec.enabled
            ):
                return _refuse("插件已卸载、配置禁用或外部工具总开关关闭")
            group = self.worlds.get(record.world_name)
            if not enabled:
                # 1) 先停止准入（handler 里的门 + 注册表）；2) 有界排空；3) 最后收进程。
                record.enabled = False
                self._unregister_mcp_tools(record)
                _deactivate_group(
                    group,
                    "已禁用（工具与会话可见性已撤销，子进程已停止）",
                    available=self._mcp_status_unlocked(record)["startup_allowed"],
                )
                client = record.client
                record.client = None
                record.definitions = ()
                # 禁用后用旧定义闭包也必须失效：代次递增，旧闭包里的 `expected` 对不上。
                record.generation += 1
                drained = True
                if client is not None:
                    self._detach_mcp_client(client)
                    drained = await client.wait_idle(MCP_DRAIN_TIMEOUT_S)
                    if not drained:
                        _LOGGER.warning(
                            "mcp server %r 禁用时仍有在途请求超过 %.1fs，强制关闭子进程",
                            record.name,
                            MCP_DRAIN_TIMEOUT_S,
                        )
                    try:
                        await client.close()
                    except Exception as exc:  # 收尾不能把管理调用变成 500
                        record.last_error = f"关闭失败：{exc}"
                        _LOGGER.warning("mcp server %r 关闭失败：%s", record.name, exc)
                self._save_world_state()
                status = self.mcp_server_status(record.name)
                return {
                    **status,
                    "ok": True,
                    "changed": before["admitted"] or before["registered"],
                    "drained": drained,
                }

            if before["admitted"] and before["client_state"] == "ready":
                return {**before, "ok": True, "changed": False, "drained": True}
            spec = record.spec
            if spec is None:
                return _refuse(record.config_error or "配置错误：无法启用")
            # TASK-03：启用前检查外部程序/脚本/工作目录/必需环境变量。
            deps = tuple(check_mcp_dependencies(spec))
            record.dependency_issues = deps
            if deps:
                detail = _dependency_detail(deps)
                record.enabled = False
                record.last_error = detail
                _deactivate_group(group, detail, available=True)
                self._save_world_state()
                return {
                    **self.mcp_server_status(record.name),
                    "ok": False,
                    "changed": False,
                    "reason": detail,
                }
            # 残留的失败/半开 client 必须先收掉，保证同一时刻只有一份子进程。
            stale = record.client
            if stale is not None:
                self._detach_mcp_client(stale)
                with contextlib.suppress(Exception):
                    await stale.close()
                record.client = None
            record.enabled = False
            # 代次递增：禁用前遗留的凭旧代次通过的闭包在重新启用后不再有效。
            gen = record.generation + 1
            record.generation = gen

            def _admission_enabled(expected: int = gen) -> bool:
                # admission_check 契约是零参调用；闭包在本次 load_mcp_server 内同步消费。
                return bool(
                    record.enabled
                    and record.generation == expected
                    and self.external_tools_enabled
                    and self.settings.allow_external_tools
                )

            try:
                client, definitions = await load_mcp_server(
                    spec,
                    image_sink=self._mcp_image_sink,
                    admission_check=_admission_enabled,
                )
            except (AgentError, OSError, ValueError) as exc:
                detail = f"启动失败：{exc}"
                record.last_error = detail
                # available=True：允许重试，不把一次失败写成永久不可用
                _deactivate_group(group, detail, available=True)
                self._save_world_state()
                if spec.required:
                    # 与启动语义一致：required server 起不来是配置错误，不能静默降级。
                    raise
                return {
                    **self.mcp_server_status(record.name),
                    "ok": False,
                    "changed": False,
                    "reason": detail,
                }
            record.client = client
            record.definitions = tuple(definitions)
            record.enabled = True
            record.last_error = None
            self._mcp_clients.append(client)
            if group is None:
                group = _mcp_group(record.world_name, "", available=True)
                self.worlds[record.world_name] = group
            _set_group_state(
                group,
                detail=_mcp_started_detail(len(definitions)),
                enabled=True,
                available=True,
                definitions=tuple(definitions),
            )
            for definition in definitions:
                self.tools.register(definition, replace=True)
            self._save_world_state()
            return {
                **self.mcp_server_status(record.name),
                "ok": True,
                "changed": True,
                "drained": True,
            }

    def _turn_deps(
        self,
        log: SessionLog,
        *,
        approver: Approver | None,
        permission: PermissionMode | None,
        bus: TypedEventBus | None,
        profile: str,
        tools: ToolRegistry | None,
        allow_subagents: bool,
        max_steps: int | None,
        config: AgentConfig | None,
        background: bool = False,
        permission_grant: PermissionGrant | None = None,
        subject: str | None = None,
        max_chars_override: int | None = None,
        is_subagent: bool = False,
        orchestration_dispatch: Mapping[str, object] | None = None,
        scheduled: TriggerRecord | None = None,
    ) -> tuple[ToolExecutor, dict[str, object], AgentConfig]:
        """造**这一轮**要用的三样东西：执行器、服务袋、Agent 配置。

        抽出来是因为常驻 Agent 需要在两个 turn 之间换掉它们（见 `rebind_agent`），
        而"怎么造"必须是同一处代码——两份实现迟早会在权限档位上分叉，
        分叉的表现是"日志里写着只读，工具却真的写了文件"。
        """

        if self.worktrees is not None:
            current = self.execution.workspace.root
            route = self.worktrees.git_route(current)
            expected = Path(log.meta.cwd).resolve() if log.meta.cwd else None
            if route is not None and route[0] not in (str(log.session_id), log.meta.parent_session):
                raise ConfigError("当前 Git 工作树由其他会话持有")
            if expected is not None and expected != current and self.worktrees.git_route(expected):
                raise ConfigError("请先恢复本会话的 Git 工作树再运行")

        async def on_ask(request: ApprovalRequest) -> None:
            log.approval_asked(
                request.tool_call_id,
                request.tool,
                str(request.danger),
                request.reason,
                request.arguments,
                must_confirm=request.must_confirm,
            )

        async def on_decided(request: ApprovalRequest, outcome: ApprovalOutcome) -> None:
            log.approval_decided(request.tool_call_id, approved=outcome.approved, note=outcome.note)

        spec = resolve(profile)
        # 「这一轮我是谁」在这里就位：`_turn_deps` 是 `agent()` 与 `rebind_agent()`
        # 的**共同**上游，写一处就同时覆盖"新建 Agent"和"两轮之间换绑"。写的是内容
        # 不是引用——`MemorySource` 与工具闭包持有的都是这个对象本身。
        self._memory_scope.profile = profile
        # 显式传入的 `tools` 优先：子代理会用父代理裁剪过的注册表调回来，
        # 那时不该再按 profile 裁一次（会把 task 自己裁掉）。
        if tools is not None:
            registry = tools
        else:
            selected = select(self.tools.names, spec.tools)
            if spec.tools is not None and not selected:
                # 拼错一个字符（`hom_*`）会让 profile 静默地变成一个什么都不能做的 Agent，
                # 而现象是"模型说它没有工具"——不报错、极难查。宁可启动就失败。
                raise ValueError(f"profile {profile!r} 没选中任何工具，检查 patterns={spec.tools}")
            _require_shell_family(profile, selected)
            registry = (
                self.tools if len(selected) == len(self.tools) else self.tools.subset(selected)
            )

        # 统一权限收窄：`Settings.permission` 是系统授权上限，请求/宿主/子代理/
        # 恢复换绑传进来的档位只能更严或相同，不能反向覆盖系统设置。
        mode = narrow_permission(self.settings.permission, permission)
        # 显式窄范围授权（`PermissionGrant`）是唯一可以比 Settings 更宽的路径，
        # 且必须作用在收窄后的档位之上、只对白名单内的全部工具生效（READONLY/DENY
        # 仍是不可突破的上限）。
        if scheduled is not None:
            if not self.scheduled_current(log, scheduled):
                raise ConfigError("定时任务的执行绑定已失效")
            # 不提供转发、委派、外部工具、后台进程管理或自行建立下一份授权的通道。
            registry = registry.subset(
                (
                    "list_dir",
                    "glob",
                    "grep",
                    "read_file",
                    "write_file",
                    "edit_file",
                    "shell",
                    "exec_argv",
                )
            )
            allow_subagents = False
            background = True
            mode = narrow_permission(mode, PermissionMode.ASK)
        elif permission_grant is not None:
            mode = permission_grant.resolve(mode, available_tools=tuple(registry.names))

        # 心跳检查回合的工具执行前有效性守卫：任务在检查期间被用户暂停/取消/改配置/
        # 撤权后，尚未执行的工具调用（含审批等待后与子代理委派）一律拒绝，防止旧检查
        # 继续产生新副作用。非心跳回合 active_check() 为 None，守卫直接放行；两个心跳
        # 控制工具由服务层自身按最新任务状态校验并返回结构化错误码。
        heartbeat = self.heartbeat

        def _validity_guard(ctx: ToolContext, tool_name: str) -> str | None:
            if (
                scheduled is not None
                and tool_name in _SCHEDULED_FILE_TOOLS
                and not _SCHEDULED_LOCAL_WRITES
            ):
                return "定时写入需要隔离任务副本及人工写回，当前环境不可用"
            if scheduled is not None and (
                not self.scheduled_current(log, scheduled)
                or ctx.session_id != scheduled.delivery_session_id
                or narrow_permission(self.settings.permission, mode) != mode
            ):
                return "定时任务已暂停、失权或执行绑定已变化；请核实该次记录"
            # 删除路径完全对齐：子代理没有审批通道，delete_path 一律确定性拒绝。
            # 依据是子会话的既有事实 log.meta.parent_session（委派时由 new_session 写入），
            # 不新造权限桶 / worktree 抽象，也不改 tool/executor.py 的审批判定逻辑。
            if tool_name == "delete_path" and getattr(log.meta, "parent_session", None):
                return (
                    "子代理没有审批通道，不能删除文件，"
                    "请在最终结论中说明需要删除的路径，由主代理发起删除"
                )
            # R11：总开关在运行中关闭后，所有执行器（含已建好的常驻/子代理）都在
            # handler 前这道同步门被拒；不依赖"重新取 schemas()"这种下一轮才生效的路径。
            definition = registry.get(tool_name) or self.tools.get(tool_name)
            # P1-B 规划模式闸门：会话处于规划模式时，除显式白名单（规划/问答/待办类）与
            # 静态 danger=READ 的工具外，写/执行类工具一律在 handler 前拒绝（含审批等待后
            # 与子代理委派）。投影只看 `log.events` 里最后一条 `plan/mode`，无事件默认
            # 关闭；读取异常时 fail-closed（视为在规划模式），不让日志故障打开闸门。
            try:
                plan_mode_on = plan_mode_of(log.events)
            except Exception:
                plan_mode_on = True
            if plan_mode_on and not tool_allowed_in_plan_mode(
                tool_name, definition.danger if definition is not None else None
            ):
                return PLAN_MODE_BLOCK_MESSAGE
            if definition is not None:
                external_reason = self._external_block_reason(definition)
                if external_reason is not None:
                    return external_reason
            # P1-C2 文件所有权隔离（编排批次子代理）：只放行写文件三件套（参数级路径由
            # `_finalize_admission` 的 ownership_block 校验）与批次上报通道；其余非 READ
            # 工具（shell / exec_argv / delete_path / apply_change / revert_change 等）
            # 在 handler 前确定性拒绝。白名单只做收窄，不放宽任何写/执行能力。
            batch_owns = self._batch_owns.get(str(log.session_id))
            if (
                batch_owns is not None
                and definition is not None
                and definition.danger is not DangerLevel.READ
                and tool_name not in _OWNED_ALLOWED_WRITE_TOOLS
            ):
                return (
                    "文件所有权隔离：编排批次子代理只能修改本批次 owns 范围内的文件"
                    "（可用工具：write_file / edit_file / propose_patch / task_batch_report；"
                    f"{tool_name} 属于写/执行类工具，已被拒绝）"
                )
            if (heartbeat is None and scheduled is None) or tool_name in _HEARTBEAT_CONTROL_TOOLS:
                return None
            active = heartbeat.active_check() if heartbeat is not None else None
            if heartbeat is not None and active is not None:
                reason = heartbeat.tool_execution_block_reason(active)
                if reason is not None:
                    return f"heartbeat check is no longer valid ({reason}); tool execution blocked"
            # 统一任务的暂停/取消/撤权复用同一道执行前最终校验：
            # 排队中的 handler 首次步进时才读，和 TASK-06 FIX-04 的窗口关闭方式一致。
            unified_reason = self.unified_tasks.tool_execution_block_reason(ctx.session_id)
            if unified_reason is not None:
                return f"{unified_reason}; tool execution blocked"
            active_task = self.unified_tasks.current_for_session(ctx.session_id)
            auth_reason = self.authorization.tool_execution_block_reason(
                ctx.session_id,
                task_id=active_task.id if active_task is not None else None,
            )
            if auth_reason is not None:
                return f"{auth_reason}; tool execution blocked"
            return None

        # 装配时绑定正式任务身份；最终准入再读同一持久投影，不能让换绑后的旧执行器
        # 跟随新任务取得更宽权限。子任务沿 links.parent_id 逐级取交集，不另存权限事实。
        scope_task = self.unified_tasks.dispatch_for_session(str(log.session_id))
        scope_id = scope_task.id if scope_task is not None else None

        def _task_operation_guard(
            tool: str, arguments: Mapping[str, Any], danger: DangerLevel
        ) -> str | None:
            try:
                bound = self.unified_tasks.dispatch_for_session(str(log.session_id))
                if (bound.id if bound is not None else None) != scope_id:
                    return "task operation binding changed; rebind required"
                if scope_id is None:
                    return None
                definition = registry.get(tool)
                for scoped in self.unified_tasks.operation_scope(scope_id):
                    reason = task_operation_block_reason(
                        scoped.operation_mode,
                        tool,
                        danger,
                        # source是领域标签，不是内置/外部标记；复用统一外部判据。
                        builtin=definition is not None
                        and not self._is_external_definition(definition),
                    )
                    if reason is not None:
                        return reason
                    if danger is not DangerLevel.READ:
                        root = self.execution.workspace.root
                        if (
                            not scoped.links.workspace
                            or Path(scoped.links.workspace).resolve() != root
                        ):
                            return "task operation workspace is missing or changed"
                        # 复用 Workspace 的真实路径/符号链接边界；不猜测无 path 的 ID 写回目标。
                        for key in definition.target_args if definition is not None else ():
                            path = arguments.get(key)
                            if not isinstance(path, str) or not path:
                                return "task edit target is missing"
                            self.execution.workspace.resolve(path)
                return None
            except Exception as exc:
                return f"task operation scope check failed: {type(exc).__name__}"

        base_policy = Policy(mode=mode)
        current_task = self.unified_tasks.current_for_session(str(log.session_id))
        default_subject = (
            current_task.source.value
            if current_task is not None and current_task.source is TaskSource.PROACTIVE
            else "background"
            if background
            else "user"
        )
        # R05：不可逆动作门禁接到子代理登记处。持久化降级时，除 READ 外的所有
        # 写/执行/破坏性工具在 handler 前被拒绝；恢复后同一次调用会重新读取状态。
        subagent_runs = self.subagent_runs

        def _irreversible_guard(
            tool_name: str, arguments: Mapping[str, Any], danger: DangerLevel
        ) -> tuple[bool, str]:
            if danger is DangerLevel.READ:
                return True, ""
            if subagent_runs.can_start_new_irreversible():
                return True, ""
            return (
                False,
                "subagent persistence degraded: new irreversible actions are blocked "
                f"(tool={tool_name})",
            )

        auth_policy: Policy = _PrecheckAuthorizationPolicy(
            self.authorization,
            session_id=str(log.session_id),
            base=base_policy,
            task_id=current_task.id if current_task is not None else None,
            subject=subject or default_subject,
            operation_guard=_task_operation_guard,
        )

        # R06：额度消费绑定当前会话/任务/主体，只在执行器 handler 前调用。
        async def _finalize_admission(
            decision: Decision,
            tool: str,
            arguments: Mapping[str, Any],
            danger: DangerLevel,
            pre_check: Callable[[], str | None] | None = None,
        ) -> Decision | None:
            # P1-C2 文件所有权路径校验：并入交给授权服务的 `pre_check` 闭包（授权锁内、
            # 消费额度前执行）——路径越界/不在 owns 内 → DENY 且不扣额度。`owns is None`
            # （主会话 / 普通 task 委派 / 只读批次）时原样透传 pre_check，行为与现状一致。
            batch_owns = self._batch_owns.get(str(log.session_id))

            # 审批等待、授权锁等待与恢复重绑后都重读任务上限；失败不询问、不扣额度。
            def _pre_with_task_scope() -> str | None:
                return (pre_check() if pre_check is not None else None) or _task_operation_guard(
                    tool, arguments, danger
                )

            effective_pre_check = _pre_with_task_scope
            if batch_owns is not None:
                base_pre = effective_pre_check
                workspace_root = self.execution.workspace.root

                def _pre_with_owns() -> str | None:
                    reason = base_pre() if base_pre is not None else None
                    if reason is not None:
                        return reason
                    return ownership_block(batch_owns, tool, arguments, workspace_root)

                effective_pre_check = _pre_with_owns
            result = await self.authorization.finalize_admission(
                decision.grant_id,
                tool,
                arguments,
                danger,
                session_id=str(log.session_id),
                task_id=decision.task_id or (current_task.id if current_task is not None else None),
                subject=subject or default_subject,
                mode=mode,
                risk=decision.risk,  # type: ignore[arg-type]
                rule=decision.rule,
                # CLOSE-04：执行器注入的最终有效性复检在授权锁内、消费额度之前
                # 执行——复检未通过则额度分文不扣，任务书"确定未执行的操作不得
                # 错误消耗授权额度"在最终准入点落实。
                pre_check=effective_pre_check,
                scheduled=scheduled is not None,
            )
            if result is None:
                return None
            final = to_decision(result, task_id=decision.task_id)
            # 保留执行器在预判之后附加的审批/任务绑定，避免拒绝结果丢失上下文。
            return final.model_copy(
                update={
                    "approval_id": decision.approval_id,
                    "task_id": decision.task_id,
                }
            )

        executor = ToolExecutor(
            registry,
            auth_policy,
            approver=approver,
            approval_timeout_s=self.settings.approval_timeout_s,
            approval_root=lambda: str(self.execution.workspace.root),
            clock=self.clock,
            on_ask=on_ask,
            on_decided=on_decided,
            spill=self.spill,
            scheduled_origin=(scheduled.id, str(scheduled.payload["created_by"]))
            if scheduled
            else None,
            remember_approvals=scheduled is None and self.settings.remember_approvals,
            # 全自动零弹窗：ALLOW 档位下三类守卫/风险门产生的 ASK 就地放行。
            # 默认开启（见 Settings.full_auto_no_ask），个别场景可配 UA_FULL_AUTO_NO_ASK=0 关闭。
            full_auto_no_ask=scheduled is None and self.settings.full_auto_no_ask,
            # 外部工具独立授权：不随 full_auto_no_ask 自动放行，必须由配置显式打开。
            allow_external_tools=self.settings.allow_external_tools,
            # 与 Agent 共用一条总线：`tools/pre-execute` 的钩子是按会话/按 App 注册的，
            # 执行器自己新建一条的话，扩展挂上去永远收不到调用——那正是"有件没接线"。
            bus=bus,
            # 重放守卫：同一会话里"结果未知的旧调用"不能被盲目重试（见 repair.uncertain_tool_calls）。
            replay_guard=_replay_guard_for(log),
            # 后台无人值守执行守卫：OS 级沙盒接入前，后台轮次即使 ALLOW 也不自动执行
            # 宿主机命令/破坏性操作（降级为逐次审批，无审批人则拒绝）。只有显式开启
            # `task_driver_allow_unattended_exec` 才放开，且只对后台轮次生效。
            unattended_exec_guard=scheduled is not None
            or (background and not self.settings.task_driver_allow_unattended_exec),
            validity_guard=_validity_guard,
            irreversible_guard=_irreversible_guard,
            admission_finalizer=_finalize_admission,
            audit=lambda _event, tool, arguments, decision: self.authorization.audit_tool_execution(
                tool,
                arguments,
                decision,
                session_id=str(log.session_id),
                task_id=current_task.id if current_task is not None else None,
            ),
            # 第一层结果治理按实际上下文预算裁剪：单条不超过预算的 2%，
            # 一批不超过预算的 8%；0 表示配置显式关闭。
            result_budget_chars=(
                min(
                    self.settings.tool_result_single_chars,
                    max(1, self.settings.max_prompt_chars // 50),
                )
                if self.settings.tool_result_single_chars > 0
                else 0
            ),
            result_batch_budget_chars=(
                min(
                    self.settings.tool_result_batch_chars,
                    max(1, self.settings.max_prompt_chars // 12),
                )
                if self.settings.tool_result_batch_chars > 0
                else 0
            ),
            # TASK-04：工具并发上限（0 = 不额外限制）。
            max_parallel=self.settings.tool_max_parallel,
        )
        services: dict[str, object] = {
            "execution": self.execution,
            "memory": self.memory,
            "skills": self.skills,
            "unified_task": self.unified_tasks,
            # 后台子代理登记处；`task` 工具的 background 模式与状态/等待工具共用它。
            # 子代理自身 services 里同样有它——但子代理默认 allow_subagents=False，
            # 拿不到 spawner，因此无法再派后台子代理（递归边界不变）。
            "subagent_runs": self.subagent_runs,
            # 会话互访：仅同工作区；发送经 session_send 回调（API 宿主复用常驻缓存，
            # 无宿主时走 Runtime.send_session_message 的锁内回退）。
            "session_store": self.store,
            "session_send": self.send_session_message,
            # 团队语义：向运行中的子代理注入消息 / 请求压缩（诚实 MVP，无通路时如实报不可用）。
            "subagent_steer": self.steer_subagent,
            "subagent_compact": self.compact_subagent,
            # P1-B 规划模式与结构化提问：服务实现都在装配层（状态来自本会话事件流 /
            # 进程内 QuestionBroker）；子代理的服务袋同样有它们，但工具按 `is_subagent`
            # 自行拒绝（子代理 log 没有父会话的 `plan/mode`，默认不在规划模式）。
            "plan_mode": _SessionPlanMode(log),
            "submit_plan": _SubmitPlan(log, self.unified_tasks),
            "ask_user": self.ask_user,
            # P1-C1 隔离工作区：worktree_manage 经服务袋拿管理器；未装配时工具返回 TOOL_BLOCKED。
            "worktrees": self.worktrees,
            # P1-C2 多智能体编排：task_batch_* 经服务袋拿编排服务（bootstrap 装配）。
            "task_batches": self.task_batches,
            # 群聊多智能体编排：orchestration_* 工具读写的编排台账（SQLite）。
            "orchestration": self.orchestration,
        }
        # 子代理标记：shell 工具族的 `sandbox_mode=subagent` 据此把本回合的 shell /
        # exec_argv 命令放进进程沙箱；主会话/其他入口不带这个键（保持非沙箱）。
        if is_subagent:
            services["is_subagent"] = True
        # 编排派发绑定：内置参与者被派发为 worker 时由 API 宿主注入（dispatch_id /
        # participant / session_id / task_id / run_id）；非 worker 回合没有这个键，
        # worker 侧工具据此明确返回 TOOL_BLOCKED。
        if orchestration_dispatch:
            services["orchestration_dispatch"] = dict(orchestration_dispatch)
        # 主动提醒：工具通过服务袋拿到调度器（与会话总线解耦，分层守门允许）。
        # P2-1：调度引擎 / 进程内计时器 / 统一通知服务（由 Runtime.create 装配，
        # 直接构造 Runtime 的测试可能为 None → 对应工具返回明确不可用）。
        # 统一任务取消结算链：task_manage 取消工具与其它入口共用
        # `task/rounds.py::cancel_unified_task`（缺 approvals 时自动跳过结算）。
        # 键序固定在 services["llm"] 之前，与逐个 if 注入时的插入顺序一致。
        for key in ("reminders", "scheduler", "timers", "notifications", "approvals"):
            value = getattr(self, key, None)
            if value is not None:
                services[key] = value
        if (
            scheduled is None
            and not background
            and not is_subagent
            and self.scheduled_sender is not None
        ):

            async def schedule_root(source: str, target: str) -> str | None:
                if source != str(log.session_id):
                    return None
                return await self.schedule_root(source, target)

            services["schedule_root"] = schedule_root
        # P2-3：翻译 / OCR 复用当前会话模型（注册表是 Runtime 属性，reload_llm 后自动
        # 取到新对象；llm_selection 是当前会话绑定的模型档案，缺省时回落默认模型）。
        services["llm"] = self.llm
        selection = self.selection_for_meta(log.meta)
        if selection is not None:
            services["llm_selection"] = selection
        # P2-3：语音与外部生成服务（由 Runtime.create 装配；直接构造 Runtime 的测试为 None）。
        # P2-4：内置浏览器运行时（无 Playwright 或直接构造 Runtime 时为 None）。
        # P2-5：Windows 桌面控制服务（控制模式状态 + 控制器）。
        # env：环境变量登记存储（模型只能经 env_list/env_create 看名称与描述）。
        # 心跳工具（heartbeat_schedule / heartbeat_report）：只在心跳检查回合内被
        # 服务层认可，普通对话里调用会被服务拒绝，不扩大模型权限。
        # 键序固定在 llm_selection 之后，与原逐个注入顺序一致。
        for key in (
            "voice",
            "generation",
            "browser",
            "desktop_control",
            "env_store",
            "heartbeat",
        ):
            value = getattr(self, key, None)
            if value is not None:
                services[key] = value
        # 刻意**不**把 `exec_jobs` 放进服务袋：三件 shell 工具在 `build_default_tools` 里
        # 已经共享同一个注册表，再开一条 services 通路就有两个真相，而分歧的表现是
        # "模型拿到的 job_id 读不到输出"——离装配点很远。将来浏览器/桌面通道需要它时，
        # 同样在装配处传进去。
        # 子代理能力是**按需注入**的：子代理自己的 services 里没有它，于是 `task` 工具
        # 在子代理里会明确返回"不可用"。这比一个 max_depth 计数器可靠——计数器漏减一次
        # 就是无限递归，而"服务不存在"没有状态可以搞错。
        # 预算口径：子代理共享父任务的 max_chars（上下文仍各自独立）。
        max_chars_for_children = (
            config.max_chars if config is not None else self.settings.max_prompt_chars
        )
        if allow_subagents:
            # 把**当前这个 Agent 的**注册表往下传，而不是 self.tools（全量）。
            # 否则 home_only 的 Agent 派出的子代理会拿到完整工具集，限制变成摆设。
            # 子代理必须完整继承父代理的安全约束：有效权限上限（已在 mode 中收窄）、
            # 后台执行属性（background → unattended_exec_guard）、显式工具授权范围
            # （permission_grant）与审批中继（_RelayApprover 保留 must_confirm）。
            services["subagent"] = self._make_spawner(
                log,
                approver,
                mode,
                registry=registry,
                profile=profile,
                permission_grant=permission_grant,
                background=background,
                max_parallel=self.settings.subagent_max_parallel,
                max_chars=max_chars_for_children,
            )
        # 后台提炼只装配给**顶层** Agent。判据是 `tools is None`：`_make_spawner`
        # 给子会话传的是它自己的注册表，于是子代理这里一定是 not None。
        # 少了这一条，提炼子会话也会去提炼——一条自己喂自己的链路，几轮之后
        # 每个会话都在生会话。
        if (
            scheduled is None
            and tools is None
            and scope_id is None
            and self.settings.experience_extract != "off"
        ):
            services["experience_extract"] = ExtractHook(
                mode=self.settings.experience_extract,
                spawn=self._make_extract_spawner(log, profile=profile),
                cancel=self._extract_cancel,
            )

        if scheduled is not None:
            # loop 会按用户文本里出现的任务号追溯正式任务。定时外部输入不是用户变更，
            # 不提供该服务，也不向本轮暴露会话转发、调度、外接服务等非白名单能力。
            @contextlib.contextmanager
            def _scheduled_commit(
                ctx: ToolContext, tool: str, path: str, verify_path: Callable[[], None]
            ) -> Iterator[None]:
                scheduler = self.scheduler
                if scheduler is None or tool not in _SCHEDULED_FILE_TOOLS:
                    raise PermissionError("定时写入缺少有效执行环境")
                # 准备临时文件会让出执行权。仍在原 invoke Task 内复核原来那次准入，
                # 不创建新授权、不再次扣额；同步替换期间不让暂停/撤销调度插队。
                with scheduler.guard_prompt_commit(scheduled):
                    try:
                        verify_path()
                        blocked = _validity_guard(ctx, tool)
                        allowed, reason = _irreversible_guard(
                            tool, {"path": path}, DangerLevel.WRITE
                        )
                        # 路径解析及宿主复核也可能跨越授权到期点；最后读原调用的实时边界。
                        blocked = blocked or self.authorization.scheduled_commit_block_reason(
                            ctx.session_id, tool, path
                        )
                    except Exception as exc:
                        raise PermissionError("无法复核定时写入权限") from exc
                    if ctx.cancel is not None and ctx.cancel.cancelled:
                        raise PermissionError("本轮已停止，未提交文件")
                    if blocked or not allowed:
                        raise PermissionError(blocked or reason)
                    yield

            services = {
                "execution": self.execution,
                "scheduled_prompt": True,
                "scheduled_commit": _scheduled_commit,
            }

        cfg = config or AgentConfig(
            # 请求带了步数就按请求走。这是"通道耐心"而不是"机器能力"，
            # 所以只能由调用方定：同一个进程同时在服务终端和电话时，
            # 用一个全局值必然要委屈其中一头。
            max_steps=self.settings.max_steps if max_steps is None else max_steps,
            max_chars=self.settings.max_prompt_chars,
            compact_at=self.settings.compact_at,
            compact_keep=self.settings.compact_keep,
            # 工具结果压力阈值：单 turn 内工具结果累积超过它就在 step 边界集中压一次。
            tool_result_compact_chars=self.settings.tool_result_compact_chars,
            # Context 2.0：全部单向接线（Settings → AgentConfig），Agent 不读 Settings。
            context_2_0=self.settings.context_2_0,
            context_dynamic=self.settings.context_dynamic,
            context_recall=self.settings.context_recall,
            task_state_core_chars=self.settings.task_state_core_chars,
            task_state_dynamic_chars=self.settings.task_state_dynamic_chars,
            conservative_window_tokens=self.settings.conservative_window_tokens,
            lightweight_task_ttl_turns=self.settings.lightweight_task_ttl_turns,
            # 上下文成本优化开关：Settings → AgentConfig 单向接线，默认值均保持旧行为。
            tool_discovery_threshold=self.settings.tool_discovery_threshold,
            split_dynamic_sections=self.settings.split_dynamic_sections,
            summary_warm_prefix=self.settings.summary_warm_prefix,
            # 模型窗口 token 数。`0`（默认）= **未声明**，此时发前估算整段跳过，
            # 压缩仍只由 `compact_at × max_chars` 的字符口径触发——行为与引入该字段前一致。
            # 接线方向只有这一条：`Settings.context_window` → `AgentConfig` → `TokenMeter`，
            # 让 `Agent` 自己去读 `Settings` 就会让 `agent` 分区反向依赖 `config`。
            context_window_tokens=self.settings.context_window,
            # C1-B（M21）：输出预留与安全余量。0 = 沿用 `max_tokens` / 自动 5%。
            max_output_tokens=self.settings.max_output_tokens,
            safety_margin_tokens=self.settings.safety_margin_tokens,
            # 整轮总时限。同样是单向接线：`Settings` → `AgentConfig`，
            # 让 `Agent` 自己去读 `Settings` 就会让 `agent` 分区反向依赖 `config`。
            turn_timeout_s=self.settings.turn_timeout_s,
            # 请求级总时限塞进 `RetryPolicy`（它本来就是"这一次请求怎么打"的策略），
            # 其余字段保留默认值——只改时间口径，不动重试次数与退避。
            retry=RetryPolicy(request_timeout_s=self.settings.llm_request_timeout_s),
        )
        # 子代理共享父任务的 max_chars 口径，但**其余配置仍完整来自 Settings**。
        # 不要传部分 AgentConfig 进来——`config or AgentConfig(...)` 会让整份配置
        # 退回默认值（丢掉 context_2_0/窗口/超时/compact/retry），且难归因。
        if max_chars_override is not None:
            cfg = replace(cfg, max_chars=max_chars_override)
        return executor, services, cfg

    async def steer_subagent(
        self, target_session: str, message: str, *, requester_session: str
    ) -> dict[str, Any]:
        """向运行中的子代理注入一条消息（`Agent.steer`，下一步即生效）。

        仅父会话可发（`meta.parent_session == requester_session`）；子代理不在
        `_live_subagents`（已结束、或不是本进程在跑）时如实返回 `not_running`。
        不改变子代理「一次性跑完一个 turn」的模型，不新建第二套调度。
        """
        base: dict[str, Any] = {
            "ok": False,
            "delivered": False,
            "session_id": target_session,
        }
        meta = await self._session_meta_exact(target_session)
        if meta is None:
            return {**base, "error": "not_found"}
        if meta.parent_session != requester_session:
            return {**base, "error": "not_owner"}
        agent = self._live_subagents.get(target_session)
        if agent is None:
            return {**base, "error": "not_running"}
        agent.steer(message)
        return {"ok": True, "delivered": True, "error": None, "session_id": target_session}

    async def compact_subagent(
        self, target_session: str, *, requester_session: str
    ) -> dict[str, Any]:
        """诚实 MVP：不修改压缩算法，也没有安全的「现在压缩运行中子代理」通路。

        子代理在 step 边界按预算自动压缩；已结束的子会话不再进入模型请求。这里只做
        归属校验后如实返回 `unavailable`，不假装成功。
        """
        base: dict[str, Any] = {
            "ok": False,
            "compacted": False,
            "session_id": target_session,
        }
        meta = await self._session_meta_exact(target_session)
        if meta is None:
            return {**base, "error": "not_found"}
        if meta.parent_session != requester_session:
            return {**base, "error": "not_owner"}
        return {**base, "error": "unavailable"}

    def _make_spawner(
        self,
        parent_log: SessionLog,
        approver: Approver | None,
        permission: PermissionMode | None,
        *,
        registry: ToolRegistry,
        profile: str,
        permission_grant: PermissionGrant | None = None,
        background: bool = False,
        max_parallel: int = 1,
        max_chars: int | None = None,
    ) -> SubagentSpawner:
        """造一个"开子会话并跑完一个 turn"的闭包，交给 `task` 工具。

        闭包而不是类：它捕获的三样东西（父日志、审批通道、档位）都是这次装配的局部状态，
        单独建一个类只会多一层无实质内容的样板。

        `max_parallel` 是**只读子代理**的并发上限（写任务永远串行），用闭包内的 Semaphore
        在装配层强制；`max_chars` 让子代理共享父任务的输出预算口径（上下文仍各自独立）。
        """

        # 只读子代理的并发闸门：只包住 readonly 子代理；写任务不取这个信号量。
        parallel_gate = asyncio.Semaphore(max(1, max_parallel))

        async def spawn(request: SubagentRequest, cancel: CancelToken | None) -> SubagentResult:
            parent_task = self.unified_tasks.dispatch_for_session(str(parent_log.session_id))
            parent_id = parent_task.id if parent_task is not None else None
            if parent_task is not None:
                try:
                    self.unified_tasks.operation_scope(parent_task.id)
                    if not request.readonly and parent_task.operation_mode.value == "read_only":
                        raise ValueError("read-only task cannot delegate edits")
                except Exception as exc:
                    return SubagentResult(
                        session_id="",
                        text="",
                        reason="blocked",
                        steps=0,
                        error=f"task delegation blocked: {type(exc).__name__}",
                    )
            # 不可逆门禁：写型子代理会改工作区，属于不可逆动作。一旦登记处持久化
            # 降级（JSONL 追加失败），重启后无法判定其结果，故拒绝启动新写子代理。
            # 只读子代理无副作用，不受约束，继续并行。
            if not request.readonly:
                if not self.subagent_runs.can_start_new_irreversible():
                    return SubagentResult(
                        session_id="",
                        text="",
                        reason="blocked",
                        steps=0,
                        error="subagent persistence degraded: new irreversible actions paused",
                    )
            child_log = await self.new_session(
                # 前缀让侧栏一眼看出这是子会话；[只读] 让前端与用户直接看到并发/只读属性，
                # 无需新增事件或前端字段（复用既有 title 展示位）。
                title=f"↳ [只读] {request.title}" if request.readonly else f"↳ {request.title}",
                cwd=parent_log.meta.cwd,
                parent_session=str(parent_log.session_id),
                readonly=request.readonly,
                # 个人会话的子代理同样不加载项目约定（作用域随父会话继承）。
                personal=getattr(parent_log.meta, "personal", False),
                # 子代理继承父会话选的模型；父会话用默认时这里也是 None（跟随默认）。
                model_id=getattr(parent_log.meta, "model_id", None),
            )
            # P1-C2 文件所有权：`request.owns` 非空（编排写型批次）时在 `agent(...)` 装配
            # 之前登记子会话的所有权范围——子会话执行层的 `_validity_guard` 与
            # `_finalize_admission` 据此强制"只能写 owns 匹配路径、其余非 READ 工具拒绝"。
            # 先算好 child_key 再登记，保证 agent(...) 抛异常时 finally 也能清理。
            child_key = str(child_log.session_id)
            owns = tuple(request.owns)
            if owns:
                self._batch_owns[child_key] = owns
            # 当前统一任务的委派自动登记父子关系；子任务用隔离会话，授权只继承不放大。
            step_id = request.step_id
            child_task_id: str | None = None
            # 子代理 Agent 的取消通道在 finally 显式释放（不能只等 GC）。
            child_agent: Agent | None = None

            def _abort_bound(reason: str) -> None:
                """异常/取消/超时后释放已占用的 DAG 节点，并如实回传子任务失败。"""
                if step_id is not None and parent_task is not None:
                    current = self.unified_tasks.get(parent_task.id)
                    step = (
                        next((s for s in current.plan.steps if s.id == step_id), None)
                        if current is not None
                        else None
                    )
                    if (
                        step is not None
                        and step.status is PlanStepStatus.RUNNING
                        and step.session_id == str(child_log.session_id)
                    ):
                        with contextlib.suppress(BaseException):
                            self.unified_tasks.fail_step(parent_task.id, step_id, reason)
                if child_task_id is not None and parent_task is not None:
                    child = self.unified_tasks.get(child_task_id)
                    if child is not None and child.status.value not in (
                        "completed",
                        "cancelled",
                        "archived",
                    ):
                        with contextlib.suppress(BaseException):
                            self.unified_tasks.complete(
                                child_task_id,
                                TaskVerification(
                                    verified=False,
                                    reason=f"aborted: {reason}",
                                    evidence=(str(child_log.session_id),),
                                ),
                                actor=TaskActor.SYSTEM,
                            )
                    with contextlib.suppress(BaseException):
                        self.unified_tasks.report_child(
                            parent_task.id, child_task_id, reason, ok=False
                        )

            try:
                try:
                    latest = self.unified_tasks.dispatch_for_session(str(parent_log.session_id))
                    if (latest.id if latest is not None else None) != parent_id:
                        raise ValueError("parent task binding changed during delegation")
                    if parent_task is not None:
                        self.unified_tasks.operation_scope(parent_task.id)
                except Exception as exc:
                    # new_session 有 await；父任务可能已暂停/撤权/换绑。此时尚未
                    # 领取节点或创建子任务，以明确拒绝返回，finally 仍清理登记。
                    return SubagentResult(
                        session_id=child_key,
                        text="",
                        reason="blocked",
                        steps=0,
                        error=f"task delegation blocked: {type(exc).__name__}",
                    )
                if step_id:
                    # step_id 是可信绑定点：只允许绑到当前活动/阻塞任务的就绪节点，
                    # 防止子代理结论误写别人的 DAG 或写入已完成/失败节点。
                    if parent_task is None or parent_task.status.value not in ("active", "blocked"):
                        raise ValueError("step_id requires an active or blocked unified task")
                    if step_id not in {
                        s.id for s in self.unified_tasks.ready_steps(parent_task.id)
                    }:
                        raise ValueError(f"plan step {step_id!r} is not ready")
                    self.unified_tasks.start_step(
                        parent_task.id, step_id, session_id=str(child_log.session_id)
                    )
                if parent_task is not None and parent_task.status.value in ("active", "blocked"):
                    child_task_id = f"{parent_task.id}-sub-{len(parent_task.links.child_ids) + 1}"
                    self.unified_tasks.create(
                        child_task_id,
                        request.title,
                        request.prompt,
                        source=TaskSource.SUBAGENT,
                        parent_id=parent_task.id,
                        session_id=str(child_log.session_id),
                        authorization_ref=parent_task.links.authorization_ref,
                        actor=TaskActor.SYSTEM,
                        operation_mode="read_only"
                        if request.readonly
                        else parent_task.operation_mode,
                    )
                # 父给了 capabilities 就按它裁，没给就继承父的注册表（不是全量）。
                # 两种路径都从 `registry` 出发，所以子代理**永远不会比父更大**。
                if request.capabilities:
                    names = select(registry.names, request.capabilities)
                    child_registry = registry.subset(names)
                else:
                    child_registry = registry

                # 只读强制（执行层，不依赖 prompt，也不依赖模型自觉）：
                # 1) 权限档位收窄到 READONLY —— ToolExecutor 的 Policy 会拒绝一切非 READ 工具，
                #    即使子代理在 prompt 里被诱导去写文件/执行命令，也会 fail-closed；
                # 2) 注册表裁到只读子集 —— 让模型一开始就看不到写工具，少一轮无效尝试。
                # 二者叠加才算"执行层强制"：只做 2 模型仍能通过别的工具写，只做 1 模型会反复撞墙。
                child_permission = permission
                if request.readonly:
                    child_permission = narrow_permission(
                        narrow_permission(self.settings.permission, permission),
                        PermissionMode.READONLY,
                    )
                    read_names = tuple(
                        d.name for d in child_registry.catalog() if d.danger is DangerLevel.READ
                    )
                    child_registry = child_registry.subset(read_names)

                child_cancel = cancel.child() if cancel is not None else None
                relay = (
                    _RelayApprover(approver, str(parent_log.session_id))
                    if approver is not None
                    else None
                )
                # 子代理权限不得高于父代理：继承父的有效权限上限（permission 已由
                # narrow_permission 收窄）、后台执行属性（background 决定无人值守守卫）、
                # 工具授权范围（child_registry ⊆ 父 registry；permission_grant 仍受白名单约束）。
                # 预算：子代理共享父任务的 max_chars 口径（上下文各自独立，预算上限同源）。
                agent = self.agent(
                    child_log,
                    approver=relay,
                    permission=child_permission,
                    cancel=child_cancel,
                    allow_subagents=False,  # 默认禁止递归创建子代理
                    profile=profile,
                    tools=child_registry,
                    permission_grant=permission_grant,
                    background=background,
                    # P1-9：不再传部分 AgentConfig（那会让整份配置退回默认值）。
                    # 只覆盖 max_chars，其余预算/上下文/超时/compact/retry 完整继承父配置。
                    config=None,
                    max_chars_override=max_chars if request.readonly else None,
                    subject=f"subagent:{child_task_id or child_log.session_id}",
                    # 子代理标记：`shell_sandbox=subagent`（默认）据此启用进程级沙箱。
                    is_subagent=True,
                )
                # 登记为"运行中的子代 Agent"：`agent_send` 仅对这里仍在跑的注入消息。
                # finally 负责清理，异常/取消路径同样不会留下悬空引用（child_key 已提前算好）。
                child_agent = agent
                self._live_subagents[child_key] = agent
                agent.send(request.prompt)
                # 只读子代理进入并发闸门：并发数由装配层的 Semaphore 强制，与 danger 降级
                # 无关——即使模型把 danger 判成 READ，也越不过这道闸门。
                # 写型子代理走进程级写锁：与 executor 的 parallel_when 是同一目标的
                # 两道闸（task 派发在批次层已串行，extract spawner 直调靠这里兜底），
                # 不引入第二套调度器；子代理 allow_subagents=False，不会重入此锁。
                if request.readonly:
                    async with parallel_gate:
                        result = await _run_child(agent)
                else:
                    async with self._subagent_write_lock:
                        result = await _run_child(agent)
                if result is None:  # pragma: no cover - 输入非空必然有 turn
                    reason = "turn did not run"
                    _abort_bound(reason)
                    return SubagentResult(
                        session_id=str(child_log.session_id),
                        text="",
                        reason="error",
                        steps=0,
                        error=reason,
                    )
                if child_task_id is not None and parent_task is not None:
                    ok = str(result.reason) == "completed"
                    if step_id:
                        # 写回触发它的 DAG 节点：成功只记声明态，失败只失败该节点；
                        # 两者都不冒充程序核验通过，也不放大父任务权限。
                        if ok:
                            self.unified_tasks.advance_step(
                                parent_task.id,
                                step_id,
                                result.text or str(result.reason),
                                actor=TaskActor.MODEL,
                            )
                        else:
                            self.unified_tasks.fail_step(
                                parent_task.id,
                                step_id,
                                _error_message(result.error) or str(result.reason),
                            )
                    # 子代理 turn 正常结束只是"自报完成"，不能直接成为系统已验证事实。
                    # verified=False 记为声明态；真正的核验由父任务核验器/用户给出。
                    # evidence 只指向会话 id（执行痕迹），不构成对结论正确性的证明。
                    verification = TaskVerification(
                        verified=False,
                        reason=f"declared by subagent (turn {result.reason}); awaiting parent verification",
                        evidence=(str(child_log.session_id),),
                    )
                    self.unified_tasks.complete(child_task_id, verification, actor=TaskActor.SYSTEM)
                    # report_child 的 ok 表达"子代理执行是否顺利"，不是"结论已核验"。
                    self.unified_tasks.report_child(
                        parent_task.id, child_task_id, result.text or str(result.reason), ok=ok
                    )
                return SubagentResult(
                    session_id=str(child_log.session_id),
                    text=result.text,
                    reason=str(result.reason),
                    steps=result.steps,
                    error=_error_message(result.error),
                )
            except BaseException as exc:
                # CancelledError / TimeoutError / 子会话装配异常都必须释放已占用节点。
                reason = f"subagent aborted: {type(exc).__name__}: {exc}"
                _abort_bound(reason)
                raise
            finally:
                # 同时清理文件所有权登记（仅 request.owns 非空时会登记）与运行中引用。
                self._batch_owns.pop(child_key, None)
                self._live_subagents.pop(child_key, None)
                # 子代理取消通道随这次运行结束显式释放；异常/取消路径同样执行。
                if child_agent is not None:
                    self.release_agent_control(child_key, child_agent)

        return spawn

    def _make_extract_spawner(self, parent_log: SessionLog, *, profile: str) -> ExtractSpawn:
        """造"把一个 Digest 变成一个提炼子会话"的闭包。

        **复用 `_make_spawner`**，不另写一套子会话装配：标题前缀、取消级联、
        `_run_child` 的收尾保护、工具裁剪都在那一处，抄一遍必然有一半会跟着主干漂走。

        与 `task` 工具派出的子代理只有三处不同，每处都要能说出理由：

        1. **approver 是 None；权限走显式 `PermissionGrant`。** 它唯一的工具是
           `experience_write`，写的是 `candidate`（用户确认前不生效）。后台发生在
           turn 结束之后，那时挂在这一次请求上的审批通道已经收尾——真去问就是挂到
           超时，等于没问。因此这里不再硬编码 ALLOW，而是按系统设置上限
           （`Settings.permission`）经 `PermissionGrant` 解析：只有在配置明确允许
           （ALLOW/ASK 档位）且注册表**全部工具**都落在 `experience_write` 白名单内
           时，才授予这一次窄范围写入；READONLY/DENY 仍是不可突破的上限。
        2. **注册表按任务现造**（`_experience_write_registry`）：出处校验的轮次来自
           Digest，而 Digest 只有到这一刻才知道。
        3. **capabilities 只留 `experience_write`**。这一条是安全边界：子会话没有
           `experience_confirm` / `experience_reject` / `experience_update` /
           `experience_forget`，于是"自己写一条、自己批一条"在工具集上就表达不出来。
        """

        async def spawn(task: ExtractTask, cancel: CancelToken) -> object:
            registry = self._experience_write_registry(
                turn=task.turn, kind=task.kind, span=task.span
            )
            grant = PermissionGrant(
                mode=PermissionMode.ALLOW,
                tools=frozenset({"experience_write"}),
                reason="experience_extract 候选项写入（仅 experience_write 工具）",
            )
            spawner = self._make_spawner(
                parent_log,
                None,
                None,
                registry=registry,
                profile=profile,
                permission_grant=grant,
                background=True,
            )
            # 记一份引用，`close()` 才等得到它。`current_task()` 就是 Watcher 起的
            # 那个任务——它 await 到这里，取消它等于取消整次提炼。
            running = asyncio.current_task()
            if running is not None:
                self._extract_tasks.add(running)
            try:
                return await spawner(
                    SubagentRequest(
                        prompt=task.prompt,
                        # 侧栏里要一眼看出这是后台产物，而不是自己发起的一段对话。
                        title=f"提炼经验 {task.kind}",
                        parent_session=str(parent_log.session_id),
                        turn=task.turn,
                        capabilities=("experience_write",),
                    ),
                    cancel,
                )
            finally:
                if running is not None:
                    self._extract_tasks.discard(running)

        return spawn
