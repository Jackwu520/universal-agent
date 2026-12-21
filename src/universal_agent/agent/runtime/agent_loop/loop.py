"""Agent Loop。

不是 `while True: llm()`。一个 turn 的结构是：

    turn/start
      └─ step/start
           ├─ 消费 next-step 输入（人可以在工具执行间隙插话）
           ├─ 组装 context（system + surface，带预算裁剪）
           ├─ LLM 流（带重试）→ 折叠成 assistant/message 并落盘
           ├─ 无工具调用 → 问 `agent/turn-stopping` → step/end → turn/end{completed|blocked}
           └─ 有工具调用 → tool/call + tool/start → 执行 → tool/result → step/end → 下一个 step
    turn/end{reason ∈ 7 元闭集}

四条不变量，任何重构都不能破坏：

1. **先落盘再执行。** 工具调用必须先写 `tool/call` + `tool/start` 并 flush，才允许真的执行。
   否则崩溃后恢复时无法判断"这个调用到底跑没跑"，而这两者的恢复动作完全相反。
2. **assistant 消息即使被中断也要落盘。** 否则模型下一轮会以为自己没说过话，重复同一段输出。
3. **turn/end 必须写。** 所有异常路径（包括取消、未知异常）都要落到一个结束原因上，
   半开的 turn 会让下一次恢复逻辑无从判断。
4. **取消是 `BaseException`。** 除了最外层，任何地方都不许 `except Exception` 包住 LLM 流或工具执行。
"""

from __future__ import annotations

import asyncio
import functools
import logging
import platform as platform_module
import re
import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, ClassVar

from pydantic import Field

from universal_agent.agent.context.builder.builder import (
    BuiltContext,
    ContextBuilder,
    estimate_chars,
)
from universal_agent.agent.context.builder.compact import (
    Compactor,
    carry_protected,
    carry_unfinished,
    compress_summary,
    summary_body,
)
from universal_agent.agent.context.builder.task_state import (
    RenderedTaskState,
    TaskStateBudgetError,
    build_strategy_hint,
    render_task_state,
)
from universal_agent.agent.context.experience.watch import ExperienceWatcher, ExtractHook
from universal_agent.agent.context.retrieval.hybrid import render_recall_page, search_records
from universal_agent.agent.context.session.events import (
    SessionEvent,
    SessionEventType,
    SurfaceReplace,
    TurnEndReason,
    is_message_event,
)
from universal_agent.agent.context.session.goal import SessionGoalService
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.projection import latest_todos
from universal_agent.agent.context.session.repair import TOOL_OUTCOME_UNKNOWN
from universal_agent.agent.context.session.surface import fold_surface_nodes
from universal_agent.agent.context.session.task_memory import (
    TaskMemoryService,
    TaskRecord,
    TaskSnapshot,
    _goal_is_active,
)
from universal_agent.agent.intelligence.contracts.fold import fold_chunks
from universal_agent.agent.intelligence.contracts.meter import TokenMeter, effective_input_budget
from universal_agent.agent.intelligence.contracts.types import (
    FinishChunk,
    FinishReason,
    ImageBlock,
    JsonValue,
    LlmTraceContext,
    LlmTraceSection,
    Message,
    StreamChunk,
    StrictModel,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    ToolSchema,
    Usage,
    UserMessage,
    new_llm_request_id,
)
from universal_agent.agent.intelligence.prompting.prompt import (
    BuiltPrompt,
    ContextSource,
    PromptBuilder,
    PromptContext,
    SourceBlock,
    summary_inject_limit,
    system_budget_for,
)
from universal_agent.agent.intelligence.routing.registry import (
    BudgetDecision,
    CallSpec,
    LlmRegistry,
    ModelCapability,
    ModelSelection,
)
from universal_agent.agent.intelligence.routing.retry import (
    RetryPolicy,
    RetryRecord,
    stream_with_retry,
)
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.exceptions.errors import AgentError, ErrorCode, as_agent_error
from universal_agent.agent.kernel.types.cancel import CancelCause, Cancelled, CancelToken
from universal_agent.agent.kernel.types.clock import Clock, SystemClock
from universal_agent.agent.kernel.types.execution import ToolExecution
from universal_agent.agent.kernel.types.todo import TodoItem, TodoStatus
from universal_agent.agent.runtime.agent.inbox import (
    InboxItem,
    InboxKind,
    SteeringInbox,
    is_internal_instruction,
    turn_task_id,
    turn_trigger,
)
from universal_agent.agent.runtime.agent_loop.drift import DriftDetector
from universal_agent.agent.runtime.state.events import (
    EVENT_AGENT_PRE_STEP,
    EVENT_AGENT_TURN_STOPPING,
    EVENT_ASSISTANT,
    EVENT_CHUNK,
    EVENT_COMPACTED,
    EVENT_DRIFT,
    EVENT_LLM_TRACE,
    EVENT_STEP_START,
    EVENT_TOOL_FINISH,
    EVENT_TOOL_START,
    EVENT_TURN_END,
    EVENT_TURN_START,
    AssistantEmitted,
    ChunkEmitted,
    Compacted,
    DriftNoticed,
    StepGate,
    StepStarted,
    ToolFinished,
    ToolStarted,
    TurnFinished,
    TurnStarted,
    TurnStopDecision,
    TurnStopGate,
)
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.definitions.tool_discovery import (
    ensure_tool_discovery_tools,
)
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor, ToolRun
from universal_agent.platform.infrastructure.execution.shells import detect_shell_environment
from universal_agent.security.policy.permission import Decision, DecisionKind

_LOGGER = logging.getLogger(__name__)


def _annotate_tool_result_seq(node: tuple[int, Message]) -> tuple[int, Message]:
    """把日志 seq 标到模型可见的工具结果上，供经验/证据引用定位。

    只改模型可见的渲染副本，不写回事件日志：日志仍是唯一事实源，重放时不会
    把定位前缀当成工具原始输出。重复折叠时按前缀判重，避免 `[seq=N]` 叠加。
    """
    seq, message = node
    if not isinstance(message, ToolResultMessage):
        return node
    content = list(message.content)
    if not content or not isinstance(content[0], TextBlock):
        return node
    prefix = f"[seq={seq}] "
    first = content[0]
    if first.text.startswith(prefix):
        return node
    content[0] = first.model_copy(update={"text": prefix + first.text})
    return seq, message.model_copy(update={"content": content})


# 压不动之后停几轮再试。3 轮足够让新消息把收益重新变得可观，又不至于让上下文失控。
_COMPACT_COOLDOWN_TURNS = 3
# 摘要必须比原文小到这个比例以下才算"压动了"。0.6 是经验值：
# 收益低于 40% 时，省下的 token 抵不上"细节被改写"的风险，还多花一次调用。
_COMPACT_MIN_GAIN = 0.6
# 发前预算的统一口径（C1-B）：窗口 − 输出预留 − 安全余量，由 `effective_input_budget`
# 纯函数算。没有声明窗口时沿用旧行为；`max_output_tokens=0` 沿用现有 `max_tokens`
# （`UA_LLM_MAX_TOKENS` 未配时按接口口径 2048），`safety_margin_tokens=0` 用 5% 自动值。
_DEFAULT_OUTPUT_TOKENS = 2_048
# 摘要请求的默认输出上限，与 `Compactor.summary_tokens` 的默认值保持一致。
_SUMMARY_OUTPUT_TOKENS = 3_072
_DEFAULT_SAFETY_RATIO = 0.05
# 计划进 system 的预算。`plan_note` 落在**不可裁剪**的容器里（system 免疫压缩与
# 裁剪），所以它必须自己有界：一份 200 项的计划否则会变成每一步、每一轮、永久的
# 200 行税，而没有任何机制能把它收回来。
PLAN_NOTE_MAX_ITEMS = 30
PLAN_NOTE_MAX_CHARS = 2_000
# system 占 `max_chars` 超过这个比例就告警。只报不做：AGENTS.md 与技能说明是
# 用户/项目给的，自动砍掉它们比超预算更糟。先让它可观测，再谈降级顺序。
SYSTEM_WARN_RATIO = 0.5


class TurnResult(StrictModel):
    """一个 turn 的结果快照。可序列化，直接给 API / CLI 用。"""

    turn: int
    reason: TurnEndReason
    steps: int = 0
    text: str = ""
    usage: Usage = Field(default_factory=Usage)
    error: dict[str, JsonValue] | None = None
    cancel_cause: str | None = None
    interrupted: bool = False
    # 非 COMPLETED 结束时 text 可能是"写到一半"的产物。消费者应据此渲染未完成提示，
    # 而不是把 text 当成品答案。（由 _run_turn 统一按 reason 计算。）
    partial: bool = False


class _StepBlocked(Exception):
    """`agent/pre-step` 拒绝本步进入。

    用异常而不是返回 None：`None` 是"钩子没改任何东西"的合法返回值（waterfall 的
    约定），拿它表示拒绝会让"没监听者"和"被拒绝"变成同一件事。
    """

    def __init__(self, error: dict[str, JsonValue]) -> None:
        super().__init__(str(error.get("message", "")))
        self.error = error


@dataclass(slots=True)
class AgentConfig:
    max_steps: int = 24
    max_chars: int = 160_000
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    # 压缩阈值用比例而不是绝对值：这样调 max_chars 时压缩会跟着走，
    # 不会出现"预算调大了但压缩还按旧数字触发"的错配。
    compaction: bool = True
    compact_at: float = 0.6
    compact_keep: float = 0.35
    # 工具结果压力阈值（字符）。**默认 0 = 关闭**，行为与引入前逐字一致。
    # >0 时，单 turn 内可见历史里的工具结果累积字符一旦超过它，就在 step 边界
    # 集中压一次（复用现有 Compactor，不新建压缩器）。它比 `compact_at × max_chars`
    # 小得多：后者对 300k 预算是 210k，而联网调研 30 步就能堆到 66k——等到 210k
    # 早已把窗口吃满。压完写 compaction 事件、建立新稳定前缀；每 turn 最多因压力
    # 压一次，避免反复改写同一批旧结果。
    tool_result_compact_chars: int = 0
    # 模型上下文窗口（token）。**默认 0 = 关闭**，压缩仍只由 `compact_at × max_chars`
    # 的字符口径触发——与引入本字段之前逐字一致（见 DEC-002 口径 A）。
    # 只有 > 0（或 `CallSpec.capability` 显式声明了窗口）时才在发请求前按 token
    # 估算提前压一次；它**不替代** `max_chars` 的字符裁剪，两套度量职责不重叠：
    # 字符预算决定"平时留多少历史"，token 窗口只决定"这一次会不会装不下"。
    # 生产装配见 `platform/bootstrap` 的 `_turn_deps`。
    context_window_tokens: int = 0
    # 输出预留（token）。`0` = 沿用现有 `max_tokens`（`CallSpec.params`，缺省 2048）。
    # 有效输入预算 = 窗口 − 输出预留 − 安全余量（见 `effective_input_budget`）。
    max_output_tokens: int = 0
    # 安全余量（token）。`0` = 自动 `max(256, 5% × 窗口)`；显式值按 `margin / 窗口`
    # 折算成比例传入纯函数，仍受 `effective_input_budget` 的 256 下限约束。
    safety_margin_tokens: int = 0
    # 整轮总时长上限（秒）。**默认 None = 关闭**：不记 deadline、循环顶不检查，
    # 与引入本字段之前逐字一致（DEC-003 §6.3）。它与 `max_steps` 是**两个独立闸门**，
    # 谁先到谁结束——步数上限回答"还能试几次"，时间上限回答"这一轮已经花了多久"。
    # 生产装配见 `platform/bootstrap` 的 `_turn_deps`（唯一接线方向 Settings → AgentConfig）。
    turn_timeout_s: float | None = None
    # —— Context 2.0（任务工作记忆 / 任务状态 / 混合回查 / 压缩保护）——
    # **默认 False**：关闭时事件流、system 文本与压缩/裁剪行为与引入前逐字一致，
    # 旧会话与既有断言不受影响；开启后才写任务记忆/生命周期/诊断事件并注入任务状态块。
    context_2_0: bool = False
    # 动态任务信息块（有效决策/失败记录/待确认/产物引用）是否随核心块注入 system；
    # 关闭时只保留核心任务状态，回查工具仍可手动取回动态信息。
    context_dynamic: bool = True
    # 任务回查/笔记工具（task_recall / task_note）是否可用。关闭时装配层不注册这两个
    # 工具，服务端入口也返回 TOOL_BLOCKED；核心任务状态与约束抽取不受此开关影响。
    context_recall: bool = True
    # 任务状态核心块 / 动态块的字符上限（起点配额；实际按可用预算打包，超出明说条数）。
    task_state_core_chars: int = 800
    task_state_dynamic_chars: int = 1_200
    # 未知窗口时的保守 token 窗口（**独立 opt-in，0 = 关闭**）。开启后即使模型未声明
    # 上下文窗口，也按该保守值执行发前预算判定，并在判定原因里标注 `conservative`——
    # 任务书要求不能因为窗口未知就直接跳过保护。
    conservative_window_tokens: int = 0
    # 无 Goal 的静默轻量任务在连续 N 轮没有新消息后自动过期清理（0 = 不过期）。
    lightweight_task_ttl_turns: int = 0
    # 轻量工具发现与按需加载（Context 2.0）。`tool_discovery=False` 回到"全量工具定义
    # 直接提供 + 紧预算按优先级精简"的兼容路径；`tool_discovery_threshold` 是直接提供
    # 全量定义的注册工具数上限（常用小工具集直接全给；超过后只常驻必要工具 + 发现入口，
    # 其余按需 search/load）。
    tool_discovery: bool = True
    tool_discovery_threshold: int = 32
    # 段级增量：把"只活一步"的瞬时节（drift / steps）从 system 移到 user 快照，
    # 让 system 前缀在多数步骤间字节稳定（前缀缓存命中）。system 仍是单例，
    # 折叠 / 压缩 / 预算体系不变。默认关闭：瞬时节进 system 与日志是既有契约
    # （见 test_stages/test_turn_stopping/test_drift），开启前需同步这些断言；
    # 且收益依赖网关前缀缓存，100 万窗口下收益有限。设 True 开启。
    split_dynamic_sections: bool = False
    # 摘要 warm prefix：把上一轮真实入院的 system 逐字放在摘要请求最前，命中 KV 缓存。
    # 默认关闭——它改变摘要请求的消息结构（首条从 UserMessage 变 SystemMessage），
    # 且收益依赖网关真的按前缀缓存计费。网关支持缓存时设 True 开启。
    summary_warm_prefix: bool = False


class AgentStatus(StrEnum):
    """Agent 现在在忙吗。

    缺它的后果很具体：外部（手机、语音、另一个会话）想投递消息时，只能靠**撞一次 409**
    才知道"它在跑"。那不是查询，是探测——探测失败还要重试，重试本身又是一次请求。
    """

    IDLE = "idle"
    RUNNING = "running"


def _safety_ratio(config: AgentConfig, window: int | None) -> float:
    """显式 `safety_margin_tokens` 折算成比例；0 或窗口未知时用 5% 自动值。"""
    if window is not None and window > 0 and config.safety_margin_tokens > 0:
        return config.safety_margin_tokens / window
    return _DEFAULT_SAFETY_RATIO


def _compactor_for(
    config: AgentConfig,
    *,
    capability: ModelCapability | None = None,
) -> Compactor | None:
    """按配置造压缩器。`__init__` 与 `rebind` 共用，避免两处阈值算法各自漂移。

    C1-B（M17/§6.4）：声明了窗口时，摘要请求自身也要装进窗口——把
    `effective_input_budget(窗口, 输出=摘要默认上限).input_budget` 交给 `Compactor`，
    夹住 `transcript_chars` 与 `summary_tokens`。未声明窗口时传 None，行为逐字不变。

    `capability` 给了就用它作为本次调用的生效能力（由 `_effective_capability(spec)`
    合并 `CallSpec.capability` 与 `AgentConfig` 兜底），与 `_summary_budget_decision`
    严格同源（P3-04）；不给时退回纯 `AgentConfig` 口径（`__init__`/`rebind` 的初始对象）。
    """
    if not config.compaction:
        return None
    if capability is None:
        capability = ModelCapability(
            context_window=config.context_window_tokens or None,
            max_output_tokens=config.max_output_tokens or None,
            source="explicit",
            note="from AgentConfig",
        )
    input_budget: int | None = None
    window = capability.context_window
    if window is not None and window > 0:
        decision = effective_input_budget(
            capability,
            requested_output=_SUMMARY_OUTPUT_TOKENS,
            safety_ratio=_safety_ratio(config, window),
        )
        # 预留吃满窗口时给 0：Compactor 会把摘要输入/输出夹到最小，
        # `_maybe_compact` 在调用前也会按独立 WARNING 跳过（不落冷却）。
        input_budget = decision.input_budget if decision.enabled else 0
    return Compactor(
        threshold_chars=int(config.max_chars * config.compact_at),
        keep_chars=int(config.max_chars * config.compact_keep),
        input_token_budget=input_budget,
        retry=config.retry,
    )


class _PresendStatus(StrEnum):
    """发前闸门的三种结果。SKIP 表示 token 保护未启用；FAIL 表示压了仍不够但照发（D5）。"""

    SKIP = "skip"
    OK = "ok"
    FAIL = "fail"


@dataclass(slots=True)
class _PresendOutcome:
    status: _PresendStatus
    decision: BudgetDecision | None = None
    estimated: int | None = None
    compacted: bool = False
    # 压后重建的消息列表；未压缩时为 None（调用方沿用原列表，不重复 `_messages`）。
    messages: list[Message] | None = None
    reason: str = ""


class Agent:
    def __init__(
        self,
        *,
        log: SessionLog,
        llm: LlmRegistry,
        executor: ToolExecutor,
        prompt: PromptBuilder | None = None,
        context: ContextBuilder | None = None,
        bus: TypedEventBus | None = None,
        selection: ModelSelection | None = None,
        sources: Sequence[ContextSource] = (),
        services: Mapping[str, object] | None = None,
        cancel: CancelToken | None = None,
        clock: Clock | None = None,
        config: AgentConfig | None = None,
        extra_rules: tuple[str, ...] = (),
    ) -> None:
        self._log = log
        self._llm = llm
        self._executor = executor
        self._prompt = prompt or PromptBuilder()
        self._config = config or AgentConfig()
        # 显式注入的 context 不许被 `rebind` 覆盖：它是调用方刻意给的装配，
        # 而 rebind 换的是"每轮参数"，两者不是一回事。
        self._context_injected = context is not None
        self._context = context or ContextBuilder(
            max_chars=self._config.max_chars,
            recall_hint=bool(self._config.context_2_0 and self._config.context_recall),
        )
        self._bus = bus or TypedEventBus()
        self._selection = selection
        self._sources = tuple(sources)
        # 由装配层给出的"这一轮要额外遵守的硬规则"。PromptContext 里那个字段从建好
        # 起一直没人传，于是所有世界级约束都被抄进工具描述了——这里终于接上。
        self._extra_rules = extra_rules
        self._services: dict[str, object] = dict(services or {})
        self._cancel = cancel or CancelToken()
        self._clock = clock or SystemClock()
        # 目标服务由 Agent 自己造，而不是让装配处传：它和 `_log` 一对一，
        # 装配处再传一份只会多出"两个服务读同一个日志"的可能。
        # 子代理各持自己的 log，于是目标天然隔离——父代理的目标不会漏进子代理。
        self._goal = SessionGoalService(log, clock=self._clock)
        self._services.setdefault("goal", self._goal)
        # 任务工作记忆（Context 2.0）：与 log 一对一，与 goal 同理由 Agent 自己造；
        # 工具通过 `services["task_memory"]` / `services["task_recall"]` 访问，
        # 工具层不 import session（分层约束）。开关关闭时服务仍存在但不写事件。
        self._task_memory = TaskMemoryService(log, clock=self._clock)
        self._services.setdefault("task_memory", self._task_memory)
        self._services.setdefault("task_recall", self._recall_task_memory)
        # —— 轻量工具发现/按需加载（Context 2.0）——
        # 只在开启时幂等注册发现入口（tool_search/tool_load）；关闭时注册表与旧行为逐字一致。
        # 已加载工具集合是会话内状态：任务切换/撤销后重建，卸载的工具按注册表实时过滤。
        self._loaded_tools: set[str] = set()
        self._discovery_query_count = 0
        self._compaction_stats: dict[str, int] = {"success": 0, "degraded": 0, "failed": 0}
        self._last_compaction_end_seq: int | None = None
        self._source_failures: list[str] = []
        if self._config.context_2_0 and self._config.tool_discovery:
            try:
                ensure_tool_discovery_tools(self._executor.registry)
            except Exception:
                _LOGGER.warning(
                    "tool discovery registration failed (session=%s)",
                    self.session_id,
                    exc_info=True,
                )
        self._services.setdefault("tool_discover", self._tool_discover)
        self._services.setdefault("tool_load", self._tool_load)
        # 任务状态块缓存：信息未变（任务记录/目标/计划/请求焦点都没变）时复用上次渲染。
        self._task_state_cache: tuple[tuple[object, ...], RenderedTaskState] | None = None
        self._task_state_note: str | None = None
        self._task_dynamic_note: str | None = None
        # R08：本轮"可提出正式任务书变更"的提示（仅当有关联正式任务且有用户原话）。
        self._brief_change_hint: str | None = None
        self._seen_requirements_versions: dict[str, int] = {}
        # 本轮用户原话（动态块的相关性焦点）；只在 `_run_turn` 开头重置。
        self._turn_user_text = ""
        # 诊断事件指纹：状态没变时不每步重复写同一条。
        self._diag_sig: tuple[object, ...] | None = None
        # 后台经验提炼。装配层给的是"模式 + 怎么开子会话 + 共同的取消令牌"，去重、
        # 单飞、冷却都由 Watcher 自己管。没给就一个都不建——`off` 在装配层就已经被
        # 过滤掉了，这里只是兜底，保证 `agent/runtime` 不因为一个可选能力而要求它存在。
        self._watcher: ExperienceWatcher | None = None
        self._bind_watcher()
        self._inbox = SteeringInbox()
        self._steps = 0
        self._running = False
        # 这个取消令牌是否已经被某一轮用过。见 `run_turn` 开头的那段判断。
        self._cancel_used = False
        # 已经入院的 system 文本。从日志恢复而不是从空开始：续接一个已有会话时，
        # 上一条 system 可能只是"差几分钟的前一天"，从空开始会白写一条一模一样的。
        self._admitted_system: str | None = log.last_system_text()
        # 上一次为"system 超预算"告警时的字符数。只在它继续变大时再报：
        # 每一步都报一条同样的告警，等于没有告警。
        self._system_warned_chars = 0
        # 上一次装配出来的 system 明细（分节字符数、被降级了哪几节）。`_messages`
        # 用它记账，`_warn_if_system_too_large` 用它判断"降级是否已经尽力"。
        self._last_prompt: BuiltPrompt | None = None
        # LLM 请求追踪的身份：子会话由 parent_session 标记，主代理不需要伪造父子关系。
        self._trace_parent_session: str | None = (
            str(log.meta.parent_session) if getattr(log.meta, "parent_session", None) else None
        )
        self._trace_role = "subagent" if self._trace_parent_session else "primary"
        # 上一次的记账指纹，只为了一件事：同一份上下文不要每一步都写一条相同的日志。
        self._usage_key: tuple[object, ...] | None = None
        # 上一次报过的预算状态 `(是否仍超, 降级了哪几节)`。降级与超限是两件事：
        # 只盯 `degraded` 会把"删光了普通说明也塞不进去"当成"已适配预算"，
        # 所以两者一起进指纹——状态变了才重新记录，状态恢复后再超也能再报一次。
        self._budget_state: tuple[bool, tuple[str, ...]] | None = None
        # 漂移检测只在**一个 turn 内**成立：跨 turn 的"同一错误重复"含着用户没
        # 改主意的正常重试，按 turn 重置才不会把"我又问了一遍"当成打转。
        self._drift = DriftDetector()
        # 下一步要带的提醒。None 表示没漂移——每步都重算，所以它天然只活一步。
        self._drift_note: str | None = None
        # `agent/pre-step` 钩子给本步加的要求。同样只活一步，在下一步进来时被覆盖。
        self._step_notes: tuple[str, ...] = ()
        # 上一步 `agent/turn-stopping` 判定 NUDGE 时留下的提醒。
        #
        # 为什么不直接写进 `_step_notes`：下一步开头 `_enter_step` 的返回值会**覆盖**
        # 它（`self._step_notes = gate.notes`），一次 NUDGE 的提醒于是在发出它的
        # 下一步开头就消失了。两路提醒来源不同、都该进 system，所以另存一份、在那
        # 一处合并，且合完就清空——提醒只活一步，和 pre-step 的 notes 同寿。
        self._turn_stop_notes: tuple[str, ...] = ()
        # 压缩冷却：失败或收益不足时跳过若干轮。没有它，一次配置错误会让每个 turn
        # 都重试一次注定失败的摘要调用——日志里全是同一行 warning，而上下文一点没短。
        self._compact_resume_turn = 0
        # 工具结果压力压缩的基线：上次因压力压缩**之后**可见的工具结果字符数。
        # 触发条件是"相对基线又新增了 threshold"，而不是"绝对超过 threshold"——
        # 后者会在压完后（仍留着 keep 量）立刻再次触发，反复改写同一批旧结果。
        # 基线制保证每次压的都是**新攒出来的**旧结果，符合"避免反复修改旧结果"。
        self._tr_pressure_baseline = 0
        self._compactor = _compactor_for(self._config)
        # token 记账 + 发前估算。没声明窗口时它照样逐步 `record`（成本是一次字段加法），
        # 但 `_drive` 里的发前闸门整段跳过——默认路径零估算、零事件、零额外调用。
        self._meter = TokenMeter(context_window=self._config.context_window_tokens or None)
        # 最近一次发前闸门的判定与估算（只供观测/`settings_view` 快照，不参与决策）。
        self._last_estimated_input: int | None = None
        self._last_guard_decision: BudgetDecision | None = None
        self._last_guard_window: int | None = None
        # 未启用保护的跳过日志指纹：同一原因只记一条 INFO，避免每轮重复刷屏。
        self._presend_skip_reason: str | None = None
        # 本轮整轮的截止时刻（`time.monotonic()` 口径）。None = 没有时限。
        # 每轮在 `_run_turn` 里重算一次，不跨 turn 存活：`turn_timeout_s` 是"这一轮
        # 能花多久"，不是"这个会话总共能花多久"（跨 turn 预算属另一项决策）。
        self._turn_deadline: float | None = None

    # —— 属性 ——

    @property
    def session_id(self) -> str:
        return str(self._log.session_id)

    @property
    def task_memory(self) -> TaskMemoryService:
        """任务工作记忆服务（只读投影 + 生命周期/笔记写入入口，供运行时与测试观测）。"""
        return self._task_memory

    @property
    def inbox(self) -> SteeringInbox:
        return self._inbox

    @property
    def cancel_token(self) -> CancelToken:
        return self._cancel

    @property
    def status(self) -> AgentStatus:
        """现在在跑 turn 吗。只读快照，外部用它决定"要不要唤醒"。"""
        return AgentStatus.RUNNING if self._running else AgentStatus.IDLE

    # —— 输入 ——

    def send(
        self,
        text: str,
        *,
        kind: InboxKind = InboxKind.NEXT_TURN,
        source: str = "user",
        task_id: str | None = None,
        images: tuple[ImageBlock, ...] = (),
    ) -> InboxItem:
        """入队并**唤醒**一轮。`source` 决定它落盘时是用户原话还是内部指令。

        `source` 直接透传给 `push`：分派权在 `_admit`，那里只认可信来源白名单
        （`inbox.INTERNAL_INSTRUCTION_SOURCES`）。所以传一个外部来源进来，得到的
        仍然是一条用户消息——不会因为"调了内部接口"就提权。

        `task_id` 只被记录，不校验任务是否存在：本阶段还没有 Task 状态机，
        凭空拒绝一个"查不到的任务"会让调用方以为任务系统已经在了。

        `images` 是随消息附上的图片块（聊天窗口粘贴/上传）。默认空，纯文本输入
        与从前逐字一致。图片路径在 `_admit` 里转成 `ImageBlock` 落进 user 消息，
        由既有 `openai_compat` 多模态链路发给模型。
        """
        return self._inbox.push(text, kind=kind, source=source, task_id=task_id, images=images)

    def steer(self, text: str) -> InboxItem:
        return self._inbox.push(text, kind=InboxKind.NEXT_STEP)

    def inject(self, text: str, *, source: str = "user", task_id: str | None = None) -> InboxItem:
        """入 next-step 队列，但**不唤醒**——调用方不因为它启动一个 turn。

        和 `steer` 的区别只在唤醒：`steer` 的语义是"我这句话很重要，你现在就看"，
        `inject` 是"顺便告诉你一件事，你忙完再说"。后者在空闲时不该凭空启动一轮
        （那会花一次模型调用去回答一句闲聊），而是在下一个**已被接纳**的 step 边界
        作为 user 消息进上下文。没有这个区分，任何通知都会把空闲的 agent 叫起来干活。
        """
        return self._inbox.push(text, kind=InboxKind.NEXT_STEP, source=source, task_id=task_id)

    def cancel(self, cause: CancelCause = CancelCause.USER, *, reason: str | None = None) -> None:
        self._cancel.cancel(cause, reason=reason)

    def rebind(
        self,
        *,
        executor: ToolExecutor | None = None,
        bus: TypedEventBus | None = None,
        config: AgentConfig | None = None,
        services: Mapping[str, object] | None = None,
        llm: LlmRegistry | None = None,
    ) -> None:
        """常驻 Agent 在两个 turn 之间换掉**每轮参数**。

        为什么需要它：`bus` 是这一次的 SSE 通道，`executor` 带着这一次的权限档位与
        审批人，`config` 带着这一次的步数上限——它们都属于"这一轮"，而 log、inbox、
        已入院的 system 属于"这个会话"。常驻之后后者跨请求存活，前者必须能换，
        否则第二条请求会把事件发进一条已经关闭的 SSE 连接。

        `llm` 一起换：`reload_llm()` 换的是 Runtime 持有的 registry 对象，常驻 Agent
        手里还握着旧对象时，设置页写着新模型、实际请求仍走旧 provider——而且
        `CallSpec.capability` 会一直停在旧模型的窗口。

        运行中拒绝：换掉正在用的执行器，等于让同一次工具调用前后看到两套策略。
        """
        if self._running:
            raise AgentError(
                "cannot rebind a running agent",
                code=ErrorCode.CONFIG_INVALID,
            )
        if llm is not None:
            self._llm = llm
        if executor is not None:
            self._executor = executor
            # 换了执行器（权限档位/注册表可能不同）：旧的按需加载集合不能沿用。
            self._loaded_tools.clear()
        if bus is not None:
            self._bus = bus
        if services is not None:
            # `goal` / 任务记忆由 Agent 自己造（与 log 一对一），装配层传进来的不能顶掉它们。
            merged = dict(services)
            merged.setdefault("goal", self._goal)
            merged.setdefault("task_memory", self._task_memory)
            merged.setdefault("task_recall", self._recall_task_memory)
            # 工具发现/按需加载与 goal、task_memory 一样由 Agent 自己持有：装配层
            # 传入的 services（memory/attachments/…）若覆盖掉它们，tool_load 会在
            # rebind 后的轮次里报"未装配"，模型拿不到按需工具的完整 schema——
            # 经验写入等能力就卡在这一步，而不是自身的 span 校验。
            merged.setdefault("tool_discover", self._tool_discover)
            merged.setdefault("tool_load", self._tool_load)
            self._services = merged
            # 提炼的装配也跟着换：父日志、权限档位、审批通道都变了。去重与冷却**不换**。
            self._bind_watcher()
        if config is not None:
            self._config = config
            self._compactor = _compactor_for(config)
            # 压力阈值换了就重置基线，让新阈值从当前历史重新起算。
            self._tr_pressure_baseline = 0
            # 任务状态缓存由配置与日志派生的键控制；配置换了（例如 `context_2_0` 开关
            # 或块预算变化）直接清掉，旧的渲染结果不能跨配置复用。
            self._task_state_cache = None
            self._task_state_note = None
            self._task_dynamic_note = None
            self._loaded_tools.clear()
            if not self._context_injected:
                self._context = ContextBuilder(
                    max_chars=config.max_chars,
                    recall_hint=bool(config.context_2_0 and config.context_recall),
                )
            # 与 `_compactor` 同一个模式：换配置就换掉所有**由配置派生**的对象。
            # 不换的后果很具体：窗口从 0 改成 4000 之后，meter 仍按"没有窗口"算压力，
            # 发前检查于是永远不触发——配置写着 4000，行为却是关的。
            # 代价（取舍）：`MeterSnapshot` 的累计量（calls / tokens）从这一轮起重新累计。
            # 接受的依据是**当前没有任何消费者读这些累计值**（`snapshot()` 全仓无调用方），
            # 而且"拿旧窗口算新请求的压力"是错的，比丢一份没人读的计数严重得多。
            # 将来若要出账单，必须改成"保留累计量、只换窗口"（同时调整 `context_pressure`，
            # 它同样依赖窗口）。
            self._meter = TokenMeter(context_window=config.context_window_tokens or None)
            # 旧模型/旧窗口下的发前估算与判定不能残留（T20 同一条纪律）。
            self._last_estimated_input = None
            self._last_guard_decision = None
            self._last_guard_window = None
        if self._config.context_2_0 and self._config.tool_discovery:
            try:
                ensure_tool_discovery_tools(self._executor.registry)
            except Exception:
                _LOGGER.warning(
                    "tool discovery registration failed on rebind (session=%s)",
                    self.session_id,
                    exc_info=True,
                )

    def _bind_watcher(self) -> None:
        """按当前服务袋装配（或换绑）后台提炼。

        三种情况各有各的处理，混在一起会得到"有时候提炼两次"这种难查的错：

        - 服务袋里没有/不是 `ExtractHook` → 什么都不动。已经建好的 Watcher 保留：
          常驻 Agent 的某一次请求可能没带这个能力（例如子代理），撤掉它等于把
          "这个会话提炼过什么"一起丢掉。
        - 还没建过 → 建一个。
        - 已经建过 → 只换 hook（`rebind`）。**不重建**：去重与冷却记的是会话级事实。
        """
        hook = self._services.get("experience_extract")
        if not isinstance(hook, ExtractHook):
            return
        if self._watcher is None:
            self._watcher = ExperienceWatcher(hook, clock=self._clock)
        else:
            self._watcher.rebind(hook)

    async def aclose_watcher(self) -> None:
        """取消并等待后台提炼收尾。幂等；没有 Watcher 时什么都不做。

        生产路径上不是由它来兜底：`Runtime.close()` 取消的是那份**共享根令牌**
        （`ExtractHook.cancel`），一次取消覆盖所有会话，不必让 Runtime 反过来持有
        每一个 `Agent`。这里留给"自己持有 Agent 的调用方"（CLI 退出、测试收尾）。
        """
        if self._watcher is not None:
            await self._watcher.close()

    # —— 主循环 ——

    async def run_until_idle(self, *, max_turns: int = 8) -> list[TurnResult]:
        results: list[TurnResult] = []
        while self._inbox.pending(InboxKind.NEXT_TURN) > 0 and len(results) < max_turns:
            result = await self.run_turn()
            if result is None:
                break
            results.append(result)
        return results

    async def run_turn(self) -> TurnResult | None:
        items = self._inbox.claim_turn()
        if not items:
            return None
        # 取消令牌是一次性的，所以"上一轮被取消"与"这一轮还没开始就被取消"必须分开：
        #
        # - **没用过的令牌被取消** → 照常中止这一轮。父代理取消子代理、宿主关停，
        #   都是在 turn 开始前就把信号发出去的；这里换新等于把取消吞掉。
        # - **已经被上一轮用过的令牌** → 换新。取消的语义只针对"正在跑的那一轮"，
        #   常驻 Agent 若沿用旧令牌，现象是"取消过一次，这个会话从此再也跑不动"。
        if self._cancel_used and self._cancel.cancelled:
            self._cancel = CancelToken()
        self._cancel_used = True
        self._running = True
        try:
            return await self._run_turn(items)
        finally:
            self._running = False

    def _admit(self, item: InboxItem) -> SessionEvent:
        """把一条输入写成日志里的事实，返回落盘的事件。

        分派只看**可信来源白名单**，不看 `source != "user"`：`source` 由调用方填写，
        把"不是 user"当成"是内部指令"等于让任何一个外部事件都能提权成 developer。
        """
        if is_internal_instruction(item):
            return self._log.developer_message(item.text, source=item.source)
        return self._log.user_message(item.text, images=item.images)

    async def _run_turn(self, items: list[InboxItem]) -> TurnResult:
        admitted: list[tuple[SessionEvent, InboxItem]] = []
        try:
            for item in items:
                admitted.append((self._admit(item), item))
        except Exception:
            # 写不进日志等于用户的话没成为事实：放回队列，让调用方看见错误。
            self._inbox.return_items(items)
            raise

        self._steps = 0
        # 每个 turn 换一个检测器：计数、计划快照、停滞计时都不该跨 turn 存活。
        self._drift = DriftDetector()
        self._drift_note = None
        self._step_notes = ()
        self._turn_stop_notes = ()
        turn = self._log.last_turn() + 1
        # 整轮总时限的起点。取 **turn 开始** 而不是 step 开始：用户按"发送"到最后一个
        # token 落盘之间的一切（压缩、排队、工具）都算这一轮的账。
        # `is None` 而不是真值判断：0 与负数在语义上不是"关闭"，把它们当成关闭会让
        # 配置层的 bug 静默消失（`Settings` 已把 `<= 0` 归一成 `None`，这里是第二道闸）。
        turn_timeout_s = self._config.turn_timeout_s
        self._turn_deadline = None if turn_timeout_s is None else time.monotonic() + turn_timeout_s
        # 授权记忆按 turn 清空：上一轮批准过"开灯"，不代表这一轮也批准。
        self._executor.begin_turn(turn)
        # 从执行器读，而不是从调用方再传一份：写进日志的档位必须就是真正生效的档位，
        # 两个来源迟早会不一致，而不一致时人只会相信日志。
        permission = str(self._executor.policy.mode)
        # task_id / trigger 都从入参推导，不接受调用方直传：trigger 决定"这次执行算谁
        # 的账"，task_id 是把这一轮钉到某个任务上的那颗钉子。两者都记在 `turn/start`
        # 上，于是 `task_id → turn → step → 工具事件` 这条链才能闭合（见 `session/evidence`）。
        self._log.turn_start(
            turn,
            permission=permission,
            task_id=turn_task_id(items),
            trigger=turn_trigger(items),
        )
        # Context 2.0：任务归属、用户约束抽取、Goal 同步与跨任务归档。开关关闭时
        # 整个函数是空操作——事件流与引入前逐字一致。
        self._prepare_task_turn(admitted, turn=turn)
        # R08：用户消息落盘后，若本轮关联了正式统一任务，登记真实用户事件供确认链
        # 校验，并在上下文里给出"可提出变更"的规则提示；不发额外模型请求。
        self._sync_brief_change_context(admitted, turn=turn)
        await self._log.flush(durable=True)
        await self._bus.emit(EVENT_TURN_START, TurnStarted(turn=turn, permission=permission))

        # 只取**用户原话**：内部控制指令不是这一轮"用户说了什么"。它进 `texts`
        # 有两个具体后果——pre-step 门禁的 `StepGate.texts` 会把指令当成用户诉求，
        # `ContextSource.observe` 会按指令的措辞去匹配技能（"继续推进测试"可能
        # 顺手激活一个技能）。指令的去处只有一处：它已经作为 developer 消息落盘了。
        texts = [item.text for item in items if not is_internal_instruction(item)]
        spoken = "\n\n".join(texts)
        if spoken:
            for source in self._sources:
                source.observe(spoken)

        spec = self._llm.prepare(self._selection)
        # 压缩放在 turn 开头、第一个 step 之前：step 之间压会让同一轮里前后两次请求
        # 看到不同的历史，模型会以为自己失忆；turn 之间压则一切自洽。
        try:
            await self._maybe_compact(spec, turn)
            result = await self._drive(turn, spec, texts)
        except Cancelled as exc:
            # `_drive` 内部已经处理了取消；走到这里说明是在压缩阶段被取消的。
            # 不变量 3 要求任何路径都必须落到一个 turn/end 上，所以这里也要收尾。
            self._cancel = exc.token
            result = TurnResult(
                turn=turn,
                reason=TurnEndReason.ABORTED,
                steps=self._steps,
                cancel_cause=str(exc.cause),
                interrupted=True,
            )

        # 统一出口：非 COMPLETED 的 text 一律标 partial，消费者不得当成品答案。
        # 步数耗尽用专用错误码，不再落到 UNKNOWN。
        if result.reason is not TurnEndReason.COMPLETED:
            result = result.model_copy(update={"partial": True})
            err = dict(result.error) if result.error else None
            if err is not None and err.get("code") == str(ErrorCode.UNKNOWN):
                msg = str(err.get("message", ""))
                if "step budget exhausted" in msg:
                    err["code"] = str(ErrorCode.TURN_STEP_BUDGET_EXHAUSTED)
                    result = result.model_copy(update={"error": err})
        self._log.turn_end(
            turn,
            result.reason,
            error=result.error,
            cancel_cause=result.cancel_cause,
        )
        await self._log.flush(durable=True)
        await self._bus.emit(
            EVENT_TURN_END,
            TurnFinished(
                turn=result.turn,
                reason=result.reason,
                steps=result.steps,
                text=result.text,
                usage=result.usage,
                error=result.error,
                cancel_cause=result.cancel_cause,
                interrupted=result.interrupted,
                partial=result.partial,
            ),
        )
        # 正式 Goal 经程序核验通过后收敛任务：写一条任务生命周期记录并释放临时状态；
        # 经验提炼仍走既有 `ExperienceWatcher`（受已有的 `experience_extract` 配置控制）。
        if self._finish_task_turn(turn=result.turn):
            await self._log.flush(durable=True)
        # 非正常结束（被步数/预算/异常/取消挡住）也要留下"上次停在哪"的事实：
        # 下一次合法续跑能看到停止原因、已验证进度、待办与未决副作用。
        if self._record_turn_outcome(result):
            await self._log.flush(durable=True)
        # 后台提炼只在 turn **彻底收尾之后**看：日志已经 flush、`turn/end` 已经广播，
        # 此刻检测到的东西与用户看到的那一轮完全一致。同步调用、内部只建任务不 await，
        # 所以它既不拖慢这一轮的返回，也不会把异常抛回主循环。
        if self._watcher is not None:
            self._watcher.after_turn(turn=result.turn, events=self._log.events)
        return result

    # —— Context 2.0：任务边界 / 任务状态 / 回查 ——

    def _prepare_task_turn(
        self,
        admitted: Sequence[tuple[SessionEvent, InboxItem]],
        *,
        turn: int,
    ) -> None:
        """轮初的任务记忆维护：过期清理 → 终态核验收敛 → 任务边界 → 约束/Goal 登记。

        全部包在防御性边界里：任务记忆是辅助信息，它的内部错误不能把这一轮本身弄挂；
        出错时记 WARNING（日志既有事实不变），下一轮还能继续。
        """
        if not self._config.context_2_0:
            return
        try:
            tm = self._task_memory
            goal = self._goal.get()
            user_pairs = [
                (event.seq, item.text)
                for event, item in admitted
                if event.type is SessionEventType.USER_MESSAGE
            ]
            user_seq = user_pairs[0][0] if user_pairs else None
            user_text = "\n\n".join(text for _, text in user_pairs).strip()
            self._turn_user_text = user_text

            # 崩溃/强杀恢复：修复补出的 interrupted turn/end 在进程内没有对应的
            # turn_outcome（当时进程已死），下一次合法续跑开始前先从已核实事件补登。
            self._backfill_interrupted_outcome()
            ttl = self._config.lightweight_task_ttl_turns
            if ttl > 0:
                tm.expire_silent_lightweight(current_turn=turn, ttl_turns=ttl)
            # 目标已核验通过：把对应任务收敛为 complete（幂等）。
            if self._goal_verified(goal):
                snap = tm.snapshot
                if snap.current() and snap.current_goal_id == getattr(goal, "id", None):
                    tm.finish(
                        "complete",
                        reason="goal_verified",
                        goal_verified=True,
                        turn=turn,
                    )
            # 用户明确结束轻量任务：释放临时状态，不把这一句“结束任务”本身当成新任务。
            snap = tm.snapshot
            if (
                user_text
                and snap.current()
                and snap.current_origin == "lightweight"
                and _is_user_end_signal(user_text)
            ):
                if snap.current_task_id is not None:
                    self._deliver_task_experience(
                        snapshot=snap,
                        task_id=snap.current_task_id,
                        origin=snap.current_origin or "lightweight",
                        reason="user_ended_lightweight",
                        turn=turn,
                    )
                tm.finish("release", reason="user_ended_lightweight", turn=turn)
                self._reset_task_runtime()
                tm.mark_turn_seen(turn)
                return
            # 内部指令轮（无用户消息、无活动 Goal、也无活动任务）不自行开新任务。
            if not user_text and not _goal_is_active(goal) and tm.current_task_id is None:
                return
            boundary = tm.begin_turn(
                turn=turn,
                user_seq=user_seq,
                user_text=user_text,
                goal=goal,
            )
            switched = (
                boundary.previous_task_id is not None
                and boundary.previous_task_id != boundary.task_id
            )
            if switched:
                # 任务边界：旧任务近期消息归档（不只隔离索引，也防止旧指令经近期消息回流）。
                boundary_seq = user_seq if user_seq is not None else self._log.next_seq
                tm.archive_previous_messages(
                    boundary_seq=boundary_seq,
                    previous_task_id=boundary.previous_task_id,
                    current_task_id=boundary.task_id,
                    turn=turn,
                )
                # 任务切换：上一个任务按需加载的工具集合与渲染缓存不得带进新任务。
                self._reset_task_runtime()
            for seq, text in user_pairs:
                tm.register_user_constraints(text, user_seq=seq, turn=turn)
            tm.sync_goal(goal if _goal_is_active(goal) else None, turn=turn)
            tm.mark_turn_seen(turn)
        except Exception:
            _LOGGER.warning(
                "task memory update failed (session=%s turn=%s)",
                self.session_id,
                turn,
                exc_info=True,
            )

    def _sync_brief_change_context(
        self, admitted: Sequence[tuple[SessionEvent, InboxItem]], *, turn: int
    ) -> None:
        """用户消息落盘后：关联正式任务时登记真实用户事件、投影要求版本、给出变更提示。

        只写程序提示，不额外发模型请求、不强制首动作；是否提案由本轮模型按规则自行判断。
        """
        self._brief_change_hint = None
        if not self._config.context_2_0:
            return
        user_pairs = [
            (event.seq, item.text)
            for event, item in admitted
            if event.type is SessionEventType.USER_MESSAGE
        ]
        if not user_pairs:
            return
        service = self._services.get("unified_task")
        if service is None:
            return
        try:
            task = service.current_for_session(self.session_id)  # type: ignore[attr-defined]
            if task is None:
                # 显式给出 task_id：消息里出现已存在任务 ID 时同样视为关联。
                text = "\n".join(body for _, body in user_pairs)
                for candidate in service.list_tasks():  # type: ignore[attr-defined]
                    if candidate.id and candidate.id in text:
                        task = candidate
                        break
            if task is None:
                return
            # 让服务能核验提案的 source_event_seq 指向真实用户消息（重启后补偿同样有效）。
            service.record_session_events(task.id, self._log.events)  # type: ignore[attr-defined]
            self._project_requirements_change(task, turn=turn)
            version = getattr(task, "requirements_version", None)
            vtext = f"v{version}" if version is not None else "未标版本"
            self._brief_change_hint = (
                f"[{task.id} 为已关联正式任务，要求版本 {vtext}] 规则：纯查询/继续/讨论/假设不改版本；"
                "只有用户明确要求'正式改成/输出改为/旧方案作废'等正式变更时，才可调用 "
                "task_propose_brief_change 提交候选提案（MODEL 身份、不直接生效，须用户 PATCH 确认）。"
                "是否提案由你判断，本提示不规定首动作。"
            )
        except Exception:
            _LOGGER.warning(
                "brief change context sync failed (session=%s turn=%s)",
                self.session_id,
                turn,
                exc_info=True,
            )

    def _project_requirements_change(self, task: Any, *, turn: int) -> None:
        """要求版本较上次观测提升时，把旧要求标作废并留一条可回查的工作记忆记录。"""
        task_id = str(getattr(task, "id", "") or "")
        version = getattr(task, "requirements_version", None)
        if not task_id or not isinstance(version, int) or isinstance(version, bool):
            return
        seen = self._seen_requirements_versions.get(task_id)
        self._seen_requirements_versions[task_id] = version
        if seen is None or version <= seen:
            return
        try:
            self._task_memory.register_requirements_change(
                task_id=task_id,
                version=version,
                source_seq=getattr(task, "requirements_source_seq", None),
                normalized=str(getattr(task, "requirements_normalized", "") or ""),
                reason="user amended formal brief",
                turn=turn,
            )
        except Exception:
            _LOGGER.warning(
                "requirements change projection failed (task=%s)", task_id, exc_info=True
            )

    def _finish_task_turn(self, *, turn: int) -> bool:
        """轮末：正式 Goal 经程序核验通过后把任务收敛为 complete。返回是否写了事件。"""
        if not self._config.context_2_0:
            return False
        try:
            goal = self._goal.get()
            if not self._goal_verified(goal):
                return False
            snap = self._task_memory.snapshot
            if not snap.current() or snap.current_goal_id != getattr(goal, "id", None):
                return False
            if snap.current_task_id is not None:
                # 先按释放前的投影构造终态经验材料，再释放正文（取消/过期不在这里触发）。
                self._deliver_task_experience(
                    snapshot=snap,
                    task_id=snap.current_task_id,
                    origin=snap.current_origin or "goal",
                    reason="goal_verified",
                    turn=turn,
                )
            finished = self._task_memory.finish(
                "complete",
                reason="goal_verified",
                goal_verified=True,
                turn=turn,
            )
            if finished:
                self._reset_task_runtime()
            return finished
        except Exception:
            _LOGGER.warning(
                "task memory finish failed (session=%s turn=%s)",
                self.session_id,
                turn,
                exc_info=True,
            )
            return False

    def _reset_task_runtime(self) -> None:
        """任务边界/终态时释放临时运行时状态：发现模式按需加载集合与任务状态缓存。

        任务结束后这些临时状态不再注入新任务；历史记录本身由任务记忆按保留策略管理。
        """
        self._loaded_tools.clear()
        self._task_state_cache = None
        self._task_state_note = None
        self._task_dynamic_note = None
        self._brief_change_hint = None

    def _record_turn_outcome(self, result: TurnResult) -> bool:
        """把非正常结束（步数耗尽/预算/异常/取消）写进任务记忆，供下次合法续跑看见。

        仅 Context 2.0 且当前任务仍活动时生效；取消只记事实（不自动续跑、不重试
        未决副作用）；幂等由 `register_turn_outcome` 保证（同 turn 只写一次）。
        """
        if not self._config.context_2_0:
            return False
        reason = str(getattr(result, "reason", "") or "")
        if reason == str(TurnEndReason.COMPLETED):
            return False
        try:
            snap = self._task_memory.snapshot
            task_id = snap.current_task_id if snap.current() else None
            if task_id is None or task_id in snap.released or task_id in snap.terminal:
                return False
            todos = [item for item in latest_todos(self._log.events) if isinstance(item, dict)]
            done = [
                str(item.get("content", "")).strip()
                for item in todos
                if str(item.get("status", "")) == TodoStatus.COMPLETED.value
                and str(item.get("content", "")).strip()
            ]
            pending = [
                str(item.get("content", "")).strip()
                for item in todos
                if str(item.get("status", "")) != TodoStatus.COMPLETED.value
                and str(item.get("content", "")).strip()
            ]
            effects = self._pending_side_effects(turn=result.turn)
            error = getattr(result, "error", None) or {}
            code = str(error.get("code") or "") or None
            message = str(error.get("message") or "") or None
            if reason == str(TurnEndReason.ABORTED) and not message:
                cause = getattr(result, "cancel_cause", None)
                if cause:
                    message = f"cancelled by user ({cause})"
            created = self._task_memory.register_turn_outcome(
                turn=result.turn,
                reason=reason or "interrupted",
                steps=int(getattr(result, "steps", 0) or 0),
                error_code=code,
                error_message=message,
                done_todos=done,
                pending_todos=pending,
                pending_side_effects=effects,
                source_seq=(self._log.next_seq - 1) if self._log.next_seq > 0 else None,
            )
            return bool(created)
        except Exception:
            _LOGGER.warning(
                "task turn outcome registration failed (session=%s turn=%s)",
                self.session_id,
                result.turn,
                exc_info=True,
            )
            return False

    def _backfill_interrupted_outcome(self) -> int:
        """崩溃/强杀恢复：把修复补出的非正常 turn/end 幂等补登为任务记忆。

        `repair()` 只补写 `tool/result(TOOL_OUTCOME_UNKNOWN)` 与 `turn/end(interrupted)`，
        不认识任务记忆；进程在工具执行中被杀时 `_record_turn_outcome` 来不及运行。
        所以恢复后的第一次合法续跑要从已核实事件补登（停止原因、步骤数、已完成/待办、
        未决副作用），下一次请求才看得到。幂等由 `register_turn_outcome` 保证。
        """
        if not self._config.context_2_0:
            return 0
        try:
            events = self._log.events
            last_end = None
            for event in events:
                if event.type is SessionEventType.TURN_END:
                    last_end = event
            if last_end is None:
                return 0
            data = last_end.data if isinstance(last_end.data, Mapping) else {}
            reason = str(data.get("reason") or "")
            if not reason or reason == str(TurnEndReason.COMPLETED):
                return 0
            turn = data.get("turn")
            if not isinstance(turn, int) or isinstance(turn, bool):
                return 0
            snap = self._task_memory.snapshot
            task_id = snap.current_task_id if snap.current() else None
            if task_id is None or task_id in snap.released or task_id in snap.terminal:
                return 0
            for existing in snap.records.values():
                if (
                    existing.task_id == task_id
                    and existing.source.type == "turn_outcome"
                    and existing.source.turn == turn
                ):
                    return 0
            steps = sum(
                1
                for event in events
                if event.type is SessionEventType.STEP_START and event.data.get("turn") == turn
            )
            calls: dict[str, str] = {}
            for event in events:
                if event.type is SessionEventType.TOOL_CALL and event.data.get("turn") == turn:
                    call_id = event.data.get("tool_call_id")
                    if isinstance(call_id, str) and call_id:
                        calls[call_id] = str(event.data.get("name") or "")
            effects: list[str] = []
            for event in events:
                if event.type is not SessionEventType.TOOL_RESULT:
                    continue
                if str(event.data.get("code") or "") != TOOL_OUTCOME_UNKNOWN:
                    continue
                message = event.data.get("message")
                call_id = message.get("tool_call_id") if isinstance(message, Mapping) else None
                if not isinstance(call_id, str) or call_id not in calls:
                    continue
                name = calls[call_id]
                definition = self._executor.registry.get(name)
                if (
                    definition is not None
                    and str(getattr(definition, "danger", "")).lower() == "read"
                ):
                    continue
                effects.append(f"{name}[{call_id}]")
            todos = [item for item in latest_todos(events) if isinstance(item, dict)]
            done = [
                str(item.get("content", "")).strip()
                for item in todos
                if str(item.get("status", "")) == TodoStatus.COMPLETED.value
                and str(item.get("content", "")).strip()
            ]
            pending = [
                str(item.get("content", "")).strip()
                for item in todos
                if str(item.get("status", "")) != TodoStatus.COMPLETED.value
                and str(item.get("content", "")).strip()
            ]
            error_raw = data.get("error")
            error = error_raw if isinstance(error_raw, dict) else {}
            code = str(error.get("code") or "") or None
            message_text = str(error.get("message") or "") or None
            if reason == str(TurnEndReason.ABORTED) and not message_text:
                cause = data.get("cancel_cause")
                if cause:
                    message_text = f"cancelled by user ({cause})"
            created = self._task_memory.register_turn_outcome(
                turn=turn,
                reason=reason,
                steps=steps,
                error_code=code,
                error_message=message_text,
                done_todos=done,
                pending_todos=pending,
                pending_side_effects=effects,
                source_seq=last_end.seq,
            )
            return len(created)
        except Exception:
            _LOGGER.warning(
                "interrupted turn outcome backfill failed (session=%s)",
                self.session_id,
                exc_info=True,
            )
            return 0

    def _pending_side_effects(self, *, turn: int) -> list[str]:
        """本 turn 内已发起但没有对应结果的工具调用（只列可能改变外部状态的工具）。

        这些调用在中断前是否已经生效未知：记进任务记忆后，下次续跑应先核实再决定
        是否重试，不能盲目重放。
        """
        calls: dict[str, str] = {}
        results: set[str] = set()
        for event in self._log.events:
            data = event.data
            if event.type is SessionEventType.TOOL_CALL:
                if data.get("turn") != turn:
                    continue
                call_id = str(data.get("tool_call_id") or "")
                if call_id:
                    calls[call_id] = str(data.get("name") or "")
            elif event.type is SessionEventType.TOOL_RESULT:
                message = data.get("message")
                call_id = ""
                if isinstance(message, dict):
                    call_id = str(message.get("tool_call_id") or "")
                if not call_id:
                    call_id = str(data.get("tool_call_id") or "")
                if call_id:
                    results.add(call_id)
        pending: list[str] = []
        for call_id, name in calls.items():
            if call_id in results:
                continue
            definition = self._executor.registry.get(name)
            if definition is not None and str(getattr(definition, "danger", "")).lower() == "read":
                continue
            pending.append(f"{name}[{call_id}]")
        return pending

    def _deliver_task_experience(
        self,
        *,
        snapshot: TaskSnapshot,
        task_id: str,
        origin: str,
        reason: str,
        turn: int,
    ) -> bool:
        """任务终态后按配置把可复用事实送入既有 Experience 候选提炼流程。

        只在 `context_2_0` 开启且 `experience_extract` 已装配（非 off）时生效；
        `ask` 只记日志；取消/过期不调用本函数（不默认提炼）。候选必须经来源校验，
        这里只提供任务记录与可引用的原始事件 seq，不直接写长期记忆。
        """
        if not self._config.context_2_0 or self._watcher is None:
            return False
        try:
            from universal_agent.agent.context.experience.origin import (
                ORIGIN_EVENT_TYPES,
                seq_turns,
            )

            records = [
                record
                for record in snapshot.task_records(task_id)
                if record.current and record.text.strip()
            ]
            if not records:
                return False
            events = self._log.events
            by_seq = {event.seq: event for event in events}
            turns = seq_turns(events)
            allowed: set[int] = set()
            lines: list[str] = []
            for record in records:
                text = " ".join(record.text.split())
                seq = record.source.seq
                ref = "无 seq"
                if seq is not None and seq in by_seq and by_seq[seq].type in ORIGIN_EVENT_TYPES:
                    allowed.add(seq)
                    ref = f"seq={seq}"
                lines.append(
                    f"- [{record.id}] {record.kind}：{text[:200]}（作者={record.author}，{ref}）"
                )
            terminal = [
                event.seq
                for event in events
                if turns.get(event.seq) == turn and event.type in ORIGIN_EVENT_TYPES
            ]
            if terminal:
                allowed.add(terminal[-1])
            if not any(turns.get(seq) == turn for seq in allowed):
                return False
            earliest = min(turns.get(seq, turn) for seq in allowed)
            span = max(0, turn - earliest)
            goal = self._goal.get()
            headline = str(getattr(goal, "objective", "") or "").strip()
            if not headline:
                goal_records = [record for record in records if record.kind == "goal"]
                if goal_records:
                    headline = goal_records[0].text
                else:
                    headline = self._turn_user_text or task_id
            return self._watcher.after_task_end(
                turn=turn,
                task_id=task_id,
                origin=origin,
                reason=reason,
                span=span,
                headline=headline[:300],
                lines=lines[:40],
                seqs=sorted(allowed),
            )
        except Exception:
            _LOGGER.warning(
                "task experience delivery failed (session=%s task=%s)",
                self.session_id,
                task_id,
                exc_info=True,
            )
            return False

    @staticmethod
    def _goal_verified(goal: object | None) -> bool:
        if goal is None:
            return False
        if not bool(getattr(goal, "finished", False)):
            return False
        verification = getattr(goal, "verification", None)
        state = getattr(verification, "state", None)
        return str(state or "").lower() == "verified"

    def _original_task_request(self, snap: TaskSnapshot) -> tuple[str | None, int | None]:
        """任务原始请求（无正式 Goal 时核心块引用它，不改写用户要求）。"""
        seq = snap.current_source_seq
        if seq is not None:
            for event in self._log.events:
                if event.seq != seq:
                    continue
                if event.type is SessionEventType.USER_MESSAGE:
                    try:
                        return event.message().text, seq
                    except Exception:
                        break
                break
        if self._turn_user_text:
            return self._turn_user_text, seq
        return None, seq

    def _render_task_state_notes(self) -> tuple[str | None, str | None]:
        """渲染核心任务状态块与动态信息块；信息不变时复用缓存。

        返回 `(core, dynamic)`；未启用或当前没有活动任务时两者都是 None。
        核心块每次任务请求都保留；动态块受 `context_dynamic` 开关与字符预算约束。
        """
        if not self._config.context_2_0:
            return None, None
        try:
            tm = self._task_memory
            snap = tm.snapshot
            task_id = snap.current_task_id if snap.current() else None
            if task_id is None or task_id in snap.released or task_id in snap.terminal:
                self._task_state_cache = None
                return None, None
            goal = self._goal.get()
            raw_todos = [item for item in latest_todos(self._log.events) if isinstance(item, dict)]
            todos = [TodoItem.model_validate(item) for item in raw_todos]
            request_text, request_seq = self._original_task_request(snap)
            focus = self._turn_user_text or (request_text or "")
            # 轻量动态自主决策：只把当前任务事实投影成一句策略提示，复用首次模型请求；
            # 不新建 Planner Agent、不额外发模型请求、不把建议当授权。
            strategy_hint = build_strategy_hint(
                snap.active_records(task_id, include_shared=True),
                delegation_available=self._executor.registry.get("task") is not None,
            )
            todo_sig = tuple(
                (str(item.get("content", "")), str(item.get("status", ""))) for item in raw_todos
            )
            # 统一任务的要求版本进投影与缓存键：用户 PATCH 变更后下一请求立即看到新版本，
            # 旧摘要/缓存不会把已作废的旧要求继续当成现行指令。
            utask: Any | None = None
            unified = self._services.get("unified_task")
            if unified is not None:
                try:
                    utask = unified.current_for_session(self.session_id)  # type: ignore[attr-defined]
                except Exception:
                    utask = None
            req_version = getattr(utask, "requirements_version", None) if utask is not None else None
            key: tuple[object, ...] = (
                task_id,
                snap.last_seq,
                getattr(goal, "id", None),
                getattr(goal, "revision", None),
                getattr(goal, "phase", None),
                todo_sig,
                request_seq,
                request_text,
                focus,
                strategy_hint,
                self._config.task_state_core_chars,
                self._config.task_state_dynamic_chars,
                self._config.context_dynamic,
                req_version,
            )
            cached = self._task_state_cache
            if cached is not None and cached[0] == key:
                rendered = cached[1]
            else:
                rendered = render_task_state(
                    snap,
                    current_task_id=task_id,
                    origin=snap.current_origin,
                    goal=goal,
                    todos=todos,
                    user_request=request_text,
                    user_request_seq=request_seq,
                    focus_text=focus,
                    strategy_hint=strategy_hint,
                    max_core_chars=self._config.task_state_core_chars,
                    max_dynamic_chars=self._config.task_state_dynamic_chars,
                    unified_task=utask,
                )
                self._task_state_cache = (key, rendered)
            core = rendered.core
            dynamic = rendered.dynamic if self._config.context_dynamic else None
            self._task_state_note = core
            self._task_dynamic_note = dynamic
            return core, dynamic
        except TaskStateBudgetError as exc:
            # 最低必要内容（任务标识）都装不下：明确报错，不静默丢掉任务状态后照发。
            _LOGGER.warning(
                "task state does not fit minimum core budget (session=%s): %s",
                self.session_id,
                exc,
            )
            self._task_state_cache = None
            self._task_state_note = None
            self._task_dynamic_note = None
            self._log_context_diagnostic(
                reason="task_state_budget_exceeded",
                counts={"core_chars": 0, "core_budget": int(self._config.task_state_core_chars)},
                notes=[str(exc)],
            )
            raise
        except Exception:
            _LOGGER.warning(
                "task state rendering failed (session=%s)", self.session_id, exc_info=True
            )
            return None, None

    # task_recall 来源类型：区分"事件原文/外置快照/预览/当前文件"，让模型不把
    # 当前文件内容误读成历史观察、也不把历史观察当成当前文件真相。只新增字段，
    # 现有 seq/path/tool/version/status 一律不动。
    _RECALL_SOURCE_KINDS = ("event_raw", "spill_snapshot", "preview", "current_file", "record")

    @classmethod
    def _recall_source_kind(
        cls,
        source: Mapping[str, object],
        *,
        status: str = "active",
        event_raw: bool = False,
    ) -> str:
        """按已有出处字段推断来源类型；判不出来落 `record`（任务记录，非文件真相）。"""
        if event_raw:
            return "event_raw"
        source_type = str(source.get("type") or "")
        if source_type in ("preview", "snapshot", "spill_snapshot"):
            return "preview" if source_type == "preview" else "spill_snapshot"
        if source.get("path") and source.get("tool"):
            # 有 path + tool：当时那次工具观察留下的快照（外置或已登记），不是当前文件。
            return "spill_snapshot"
        if source.get("path"):
            return "current_file"
        if source.get("seq") and source_type == "tool_result":
            return "event_raw"
        if source.get("quote"):
            return "preview"
        return "record"

    @staticmethod
    def _recall_source_caveat(kind: str) -> str:
        """给模型的一句来源说明：当前文件不得冒充历史观察，源文件已变要明说。"""
        if kind == "current_file":
            return (
                "来源=当前文件：此处只反映该文件当前内容，不是历史观察；"
                "若源文件已改且无快照，无法还原当时内容，请以现读为准。"
            )
        if kind == "event_raw":
            return "来源=事件原文：当时那次事件的逐字文本，可能已被后续修订。"
        if kind == "spill_snapshot":
            return "来源=外置快照：当时那次工具观察的落盘快照，不等于当前文件。"
        if kind == "preview":
            return "来源=预览：仅为片段，非完整原文。"
        return "来源=任务记录：程序登记的事实条目。"

    def _recall_task_memory(
        self,
        *,
        query: str = "",
        record_id: str | None = None,
        kinds: Sequence[str] | None = None,
        include_history: bool = False,
        limit: int = 5,
        offset: int = 0,
        task: str | None = None,
        **_ignored: object,
    ) -> dict[str, object]:
        """`task_recall` 工具的服务端实现：校验任务范围后做混合检索与分页渲染。

        返回工具层约定的 Mapping（content / is_error / code / value）。不跨任务取数：
        其他任务的记录只有被用户明确标为共享（`shared=True`）才可见；已释放任务不可命中。
        """
        if not self._config.context_2_0 or not self._config.context_recall:
            return {
                "content": "任务回查未启用（Context 2.0 开关或回查开关关闭）。",
                "is_error": True,
                "code": "TOOL_BLOCKED",
            }
        raw = self._recall_raw_event(query=query, record_id=record_id, offset=offset)
        if raw is not None:
            return raw
        snap = self._task_memory.snapshot
        current = snap.current_task_id if snap.current() else None
        explicit = (task or "").strip() or None
        target_task = explicit

        def _allow_target_task(record: TaskRecord) -> bool:
            return record.shared and record.task_id == target_task

        def _allow_shared_only(record: TaskRecord) -> bool:
            return bool(record.shared)

        allowed: Callable[[TaskRecord], bool] | None
        scope: str | None
        if explicit is not None and explicit != current:
            allowed = _allow_target_task
            scope = explicit
        elif current is not None:
            allowed = None
            scope = current
        else:
            # 没有活动任务：只回查共享记录，避免把旧任务的临时记录混进来。
            allowed = _allow_shared_only
            scope = explicit
        page = search_records(
            list(snap.records.values()),
            query,
            current_task=scope,
            include_history=include_history,
            kinds=kinds,
            record_id=record_id,
            limit=limit,
            offset=offset,
            released=snap.released,
            allowed=allowed,
        )
        content = render_recall_page(page)
        # 来源类型与 record_ids 一一对齐；只新增字段，旧字段保持不变。
        source_types = [
            self._recall_source_kind(hit.source or {}, status=hit.status) for hit in page.hits
        ]
        caveats = list(dict.fromkeys(self._recall_source_caveat(kind) for kind in source_types))
        if page.hits and caveats:
            content = "\n".join([content, "", "【来源说明】", *(f"- {note}" for note in caveats)])
        value = {
            "task_id": page.task_id,
            "total": page.total,
            "next_offset": page.next_offset,
            "record_ids": [hit.id for hit in page.hits],
            "source_types": source_types,
            "source_caveats": caveats,
        }
        return {
            "content": content,
            "is_error": False,
            "value": value,
        }

    _RAW_EVENT_TYPES = frozenset(
        {
            SessionEventType.TOOL_RESULT,
            SessionEventType.USER_MESSAGE,
            SessionEventType.ASSISTANT_MESSAGE,
        }
    )
    _RAW_PAGE_CHARS = 1_200
    _RAW_SECRET_RE = re.compile(
        r"(?i)\b(api[_-]?key|secret|password|access[_-]?token|auth[_-]?token)\b(\s*[:=]\s*)"
        r"(['\"]?)[A-Za-z0-9._\-/+]{12,}"
    )

    def _recall_raw_event(
        self,
        *,
        query: str,
        record_id: str | None,
        offset: int,
    ) -> dict[str, object] | None:
        """按 `seq:<编号>` 取回被截断消息的原始片段（有界分页、同任务范围）。

        不是 `seq:` 引用返回 None，交给记录检索处理。只允许取回模型本来就收到过的
        消息/工具结果，且必须属于当前任务（任务边界之前归档的旧任务事件不返回原文）。
        每页 `_RAW_PAGE_CHARS` 字符，`offset` 是页序号；正文中的疑似凭据会被掩码。
        """
        ref = (record_id or "").strip() or (query or "").strip()
        match = re.fullmatch(r"seq:(\d+)", ref, flags=re.IGNORECASE)
        if not match:
            return None
        seq = int(match.group(1))
        task_id = self._task_memory.current_task_id
        if task_id is None:
            return {
                "content": "当前没有活动任务，不能按事件编号回查原文（不会跨任务取数）。",
                "is_error": False,
                "value": {"seq": seq, "task_id": None, "source_type": "event_raw"},
            }
        event = next((item for item in self._log.events if item.seq == seq), None)
        if event is None:
            return {
                "content": f"没有找到 seq:{seq} 对应的事件。",
                "is_error": False,
                "value": {"seq": seq, "task_id": task_id, "total_chars": 0, "source_type": "event_raw"},
            }
        if event.type not in self._RAW_EVENT_TYPES:
            return {
                "content": f"seq:{seq} 是控制面事件（{event.type}），不提供原文回查。",
                "is_error": False,
                "value": {
                    "seq": seq,
                    "task_id": task_id,
                    "event_type": str(event.type),
                    "source_type": "event_raw",
                },
            }
        boundary = self._task_archive_boundary()
        snap = self._task_memory.snapshot
        if seq <= boundary and seq != snap.current_source_seq:
            return {
                "content": (
                    f"seq:{seq} 属于已归档的旧任务，不在当前任务（{task_id}）的回查范围内；"
                    "不会跨任务取回旧任务原文。可回头查看用户明确共享的事实或询问用户。"
                ),
                "is_error": False,
                "value": {"seq": seq, "task_id": task_id, "archived": True, "source_type": "event_raw"},
            }
        try:
            message = event.message()
        except Exception:
            return {
                "content": f"seq:{seq} 的事件内容无法读取（记录已损坏或格式不兼容）。",
                "is_error": False,
                "value": {"seq": seq, "task_id": task_id, "corrupt": True, "source_type": "event_raw"},
            }
        text = getattr(message, "text", "") or ""
        text = self._RAW_SECRET_RE.sub(r"\1\2\3***", text)
        if not text:
            return {
                "content": f"seq:{seq} 没有可回查的文本内容。",
                "is_error": False,
                "value": {"seq": seq, "task_id": task_id, "total_chars": 0, "source_type": "event_raw"},
            }
        total = len(text)
        pages = max(1, (total + self._RAW_PAGE_CHARS - 1) // self._RAW_PAGE_CHARS)
        page = max(0, min(offset, pages - 1))
        start = page * self._RAW_PAGE_CHARS
        end = min(total, start + self._RAW_PAGE_CHARS)
        next_offset = page + 1 if page + 1 < pages else None
        header = (
            f"任务回查（任务 {task_id}；原始事件 seq:{seq} · {event.type} · 共 {total} 字符，"
            f"本页 {start}-{end}，第 {page + 1}/{pages} 页）"
        )
        parts = [header, "", text[start:end]]
        if next_offset is not None:
            parts.append(f"\n（还有后续内容；继续查看请用 offset={next_offset}）")
        parts.append(f"\n【来源说明】\n- {self._recall_source_caveat('event_raw')}")
        return {
            "content": "\n".join(parts),
            "is_error": False,
            "value": {
                "seq": seq,
                "task_id": task_id,
                "event_type": str(event.type),
                "total_chars": total,
                "next_offset": next_offset,
                "source_type": "event_raw",
                "source_caveat": self._recall_source_caveat("event_raw"),
            },
        }

    def _task_archive_boundary(self) -> int:
        """最近一次任务边界归档遮蔽的末端 seq（没有则 -1）。"""
        boundary = -1
        for event in self._log.events:
            if event.type is not SessionEventType.CONTEXT_TRIMMED:
                continue
            if event.data.get("reason") != "task_boundary":
                continue
            raw = event.data.get("end_seq")
            if isinstance(raw, int):
                boundary = max(boundary, raw)
        return boundary

    def _log_context_diagnostic(
        self,
        *,
        reason: str,
        counts: dict[str, int],
        notes: Sequence[str] = (),
        budget: dict[str, JsonValue] | None = None,
    ) -> None:
        """写一条不含敏感正文的上下文诊断（仅 Context 2.0 开启时；同状态去重）。"""
        if not self._config.context_2_0:
            return
        prompt = self._last_prompt
        decision = self._last_guard_decision
        budget_payload: dict[str, JsonValue] = dict(budget or {})
        if decision is not None:
            budget_payload.update(
                {
                    "guard_enabled": bool(decision.enabled),
                    "input_budget": int(decision.input_budget),
                    "output_reserve": int(decision.output_reserve),
                    "safety_margin": int(decision.safety_margin),
                    "estimated_input": (
                        int(self._last_estimated_input)
                        if self._last_estimated_input is not None
                        else -1
                    ),
                }
            )
        counts = dict(counts)
        if prompt is not None:
            counts.setdefault("system_chars", prompt.chars)
            counts.setdefault("system_degraded", len(prompt.degraded))
        sig: tuple[object, ...] = (
            reason,
            tuple(sorted(counts.items())),
            tuple(sorted((str(k), str(v)) for k, v in budget_payload.items())),
            tuple(notes),
        )
        if self._diag_sig == sig:
            return
        self._diag_sig = sig
        self._log.context_diagnostic(
            turn=self._log.last_turn(),
            step=self._steps or None,
            task_id=self._task_memory.current_task_id,
            reason=reason,
            counts=counts,
            budget=budget_payload,
            notes=list(notes),
        )

    # —— 单个 turn 的驱动 ——

    def _compaction_is_current_task(self, event: SessionEvent) -> bool:
        """这条压缩摘要是否属于当前任务（Context 2.0）。

        任务切换后旧任务的摘要不得作为当前任务的摘要注入/继承——只隔离索引不够，
        摘要里可能带着旧任务的指令与口径。旧日志/未记录 task_id 的压缩视为通用可见。
        """
        if not self._config.context_2_0:
            return True
        recorded = event.data.get("task_id")
        if recorded is None:
            return True
        return recorded == self._task_memory.current_task_id

    def _visible_summary_seq(self) -> int | None:
        """当前可见的那份摘要，它的节点身份 seq 就是最后一条 compaction 事件的 seq。

        每压一次都会把上一份摘要连同它的区间一起遮掉，所以"最后一条"必然等于
        "当前可见的那一条"。按事件类型取而不是按文本前缀猜：前缀是会漂的约定，
        事件类型是日志的事实。
        """
        for event in reversed(self._log.events):
            if event.type is SessionEventType.COMPACTION and self._compaction_is_current_task(
                event
            ):
                return event.seq
        return None

    def _visible_summary_start_seq(self) -> int | None:
        """当前可见摘要那条 `surface.replace` 的原区间起点。

        二次压缩时旧摘要节点会被一起压掉，新区间的起点必须回到这里；否则端点取自
        节点身份 seq 会得到 start > end 的非法区间（见 `Compactor.plan`）。
        """
        for event in reversed(self._log.events):
            if event.type is SessionEventType.COMPACTION and self._compaction_is_current_task(
                event
            ):
                if isinstance(event.surface, SurfaceReplace):
                    return event.surface.start_seq
                return None
        return None

    def _visible_summary_body(self) -> str | None:
        """当前可见摘要的正文（已剥前缀）。没有摘要返回 None。

        用于压缩后的一致性校验：新摘要必须继承旧摘要里"还没做完"的条目。
        """
        for event in reversed(self._log.events):
            if event.type is not SessionEventType.COMPACTION:
                continue
            if not self._compaction_is_current_task(event):
                continue
            raw = event.data.get("message")
            if not isinstance(raw, dict):
                return None
            content = raw.get("content")
            if not isinstance(content, list):
                return None
            text = "".join(
                str(block.get("text", ""))
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            )
            return summary_body(text)
        return None

    def _visible_summary_message(self) -> Message | None:
        """当前可见摘要的**完整消息**（带 `【上下文已压缩】` 前缀），没有则 None。

        直接读事件载荷，不经过 surface。原因见 `ContextBuilder.build`：摘要的身份
        seq 落在裁剪区间的数值范围内，裁剪会把它的节点一起遮蔽掉——从 surface 里
        取，取到的会是"没有摘要"。而事件永远在那里。
        """
        for event in reversed(self._log.events):
            if event.type is not SessionEventType.COMPACTION:
                continue
            if not self._compaction_is_current_task(event):
                continue
            if not is_message_event(event):
                return None
            try:
                return event.message()
            except AgentError:
                return None
        return None

    # —— token 预算闸门（C1-B） ——

    def _effective_capability(self, spec: CallSpec) -> ModelCapability:
        """合并 `CallSpec` 声明与 `AgentConfig` 兜底，得到这次调用实际生效的能力。

        `spec.capability` 是 `LlmRegistry.prepare()` 冻结的能力（来自 `UA_LLM_*` 显式
        声明或注册时给的 capability）；但 `AgentConfig.context_window_tokens` /
        `max_output_tokens` 是既有装配通道（`Settings` → `AgentConfig`），两种来源
        都有时以 `spec.capability` 为准，缺字段时回落到配置——两条入口配置同一个
        窗口/输出上限时取值一致，`_input_budget_decision`、`_summary_budget_decision`
        与压缩器预算（`_compactor_for_spec`）共用这一份结果（P3-04）。
        """
        base = spec.capability if spec.capability is not None else ModelCapability()
        updates: dict[str, int] = {}
        if base.context_window is None and self._config.context_window_tokens > 0:
            updates["context_window"] = self._config.context_window_tokens
        if base.max_output_tokens is None and self._config.max_output_tokens > 0:
            updates["max_output_tokens"] = int(self._config.max_output_tokens)
        merged = base.model_copy(update=updates) if updates else base
        if (
            self._config.context_2_0
            and merged.context_window is None
            and self._config.conservative_window_tokens > 0
        ):
            # 未知窗口 + 显式保守窗口开关（Context 2.0）：不能用"窗口未知"直接跳过保护。
            # 记录来源为 conservative，判定原因里能看到这一取值是保守假设而非模型声明。
            merged = merged.model_copy(
                update={
                    "context_window": int(self._config.conservative_window_tokens),
                    "source": "conservative",
                    "note": "declared window unknown; using configured conservative window",
                }
            )
        return merged

    def _compactor_for_spec(self, spec: CallSpec) -> Compactor | None:
        """本次调用实际生效的压缩器：摘要输入/输出预算与 `_summary_budget_decision` 同源。

        `rebind(llm=...)` 只换 registry 不传 config 时，旧 `self._compactor` 仍按旧
        `AgentConfig.context_window_tokens` 计算，而发前闸门已按新 `spec.capability`
        判断——单换模型/自定义注册 capability 时两者会分叉（P3-04）。这里在每次压缩前
        按本次生效能力现造，只在 `compaction` 关闭时返回 None。
        """
        return _compactor_for(self._config, capability=self._effective_capability(spec))

    def _requested_output(self, spec: CallSpec) -> int:
        """本次对话请求的输出预留：配置覆盖（D9）> `max_tokens` 参数 > 2048。"""
        if self._config.max_output_tokens > 0:
            return int(self._config.max_output_tokens)
        raw = spec.params.get("max_tokens")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
        return _DEFAULT_OUTPUT_TOKENS

    def _input_budget_decision(
        self,
        spec: CallSpec,
        *,
        requested_output: int | None = None,
    ) -> BudgetDecision:
        cap = self._effective_capability(spec)
        out = self._requested_output(spec) if requested_output is None else requested_output
        return effective_input_budget(
            cap,
            requested_output=out,
            safety_ratio=_safety_ratio(self._config, cap.context_window),
        )

    def _summary_budget_decision(self, spec: CallSpec) -> BudgetDecision:
        """摘要请求自身的输入预算（输出预留取摘要默认上限 `_SUMMARY_OUTPUT_TOKENS`）。"""
        return self._input_budget_decision(
            spec,
            requested_output=_SUMMARY_OUTPUT_TOKENS,
        )

    def token_guard_snapshot(self) -> dict[str, object]:
        """给 `settings_view().token_guard` 用的只读快照（D6：只回最近一次观测值）。"""
        snap = self._meter.snapshot()
        return {
            "last_estimated_input": self._last_estimated_input,
            "last_prompt_tokens": snap.last_prompt_tokens if snap.calls > 0 else None,
            "context_pressure": snap.context_pressure,
        }

    def compaction_stats(self) -> dict[str, object]:
        """压缩结果分类计数（成功 / 降级 / 失败）与最近一次压缩事件序号，供观测与报告。"""
        return {
            "success": int(self._compaction_stats["success"]),
            "degraded": int(self._compaction_stats["degraded"]),
            "failed": int(self._compaction_stats["failed"]),
            "last_compaction_seq": self._last_compaction_end_seq,
        }

    def _safe_estimate(
        self,
        messages: Sequence[Message],
        tool_specs: Sequence[ToolSchema],
        *,
        turn: int,
        step: int,
    ) -> int | None:
        """估算失败 → fail-open（返回 None 由调用方照发，退回 400 兜底）。"""
        try:
            return self._meter.estimate(messages, tool_specs)
        except Exception:
            _LOGGER.warning(
                "token estimate failed, sending without pre-flight compaction "
                "(session=%s turn=%s step=%s)",
                self.session_id,
                turn,
                step,
                exc_info=True,
            )
            return None

    async def _presend_gate(
        self,
        spec: CallSpec,
        messages: list[Message],
        tool_specs: Sequence[ToolSchema],
        *,
        turn: int,
        step: int,
        allow_compact: bool = True,
    ) -> _PresendOutcome:
        """发请求前的 token 预算闸门（C1-B，M14）。

        流程是**有限**的：最多 1 次压缩 + 1 次重估；压后仍超只记 WARNING 并照发（D5，
        由 400 兜底路径再压一次，本 turn 只一次）。三个闸门（`presend_compacted`、
        `overflow_retried`、`_COMPACT_MIN_GAIN`/冷却）叠加后最坏 2 次摘要调用（T15）。

        保护未启用（未声明窗口）时直接返回 SKIP，且**不调用 `estimate`**——默认路径
        零成本（T02）。
        """
        decision = self._input_budget_decision(spec)
        cap = self._effective_capability(spec)
        self._last_guard_decision = decision
        self._last_guard_window = cap.context_window
        if not decision.enabled:
            if self._presend_skip_reason != decision.reason:
                self._presend_skip_reason = decision.reason
                _LOGGER.info(
                    "token guard inactive: %s (session=%s)",
                    decision.reason,
                    self.session_id,
                )
            return _PresendOutcome(
                status=_PresendStatus.SKIP, decision=decision, reason=decision.reason
            )

        estimated = self._safe_estimate(messages, tool_specs, turn=turn, step=step)
        if estimated is None:
            return _PresendOutcome(
                status=_PresendStatus.OK,
                decision=decision,
                reason="estimate failed (fail-open)",
            )
        self._last_estimated_input = estimated
        if estimated <= decision.input_budget:
            return _PresendOutcome(status=_PresendStatus.OK, decision=decision, estimated=estimated)
        if not allow_compact:
            # 本 turn 已经强制压过一次；提示词仍超预算时不再压第二次（有界），
            # Context 2.0 调用方会把这里当作「发送前预算不足」明确失败，不发出超预算请求。
            return _PresendOutcome(
                status=_PresendStatus.FAIL,
                decision=decision,
                estimated=estimated,
                reason="already compacted once in this turn; still over budget",
            )

        _LOGGER.warning(
            "prompt estimated at %s tokens > input budget %s "
            "(window=%s reserve=%s margin=%s), compacting before send "
            "(session=%s turn=%s step=%s)",
            estimated,
            decision.input_budget,
            cap.context_window,
            decision.output_reserve,
            decision.safety_margin,
            self.session_id,
            turn,
            step,
        )
        compacted = await self._maybe_compact(spec, turn, force=True)
        if not compacted:
            _LOGGER.warning(
                "pre-flight compaction unavailable or made no gain; sending anyway "
                "(estimated=%s budget=%s session=%s turn=%s step=%s)",
                estimated,
                decision.input_budget,
                self.session_id,
                turn,
                step,
            )
            return _PresendOutcome(
                status=_PresendStatus.FAIL,
                decision=decision,
                estimated=estimated,
                reason="compaction unavailable or no gain",
            )

        rebuilt = self._messages(spec)
        reestimated = self._safe_estimate(rebuilt, tool_specs, turn=turn, step=step)
        if reestimated is not None:
            self._last_estimated_input = reestimated
        if reestimated is not None and reestimated <= decision.input_budget:
            _LOGGER.info(
                "pre-flight compaction brought prompt to %s tokens <= budget %s (session=%s turn=%s)",
                reestimated,
                decision.input_budget,
                self.session_id,
                turn,
            )
            return _PresendOutcome(
                status=_PresendStatus.OK,
                decision=decision,
                estimated=reestimated,
                compacted=True,
                messages=rebuilt,
            )

        _LOGGER.warning(
            "prompt still estimated at %s tokens > input budget %s after compaction; "
            "sending anyway and relying on the 400 fallback (window=%s reserve=%s margin=%s "
            "session=%s turn=%s step=%s)",
            reestimated,
            decision.input_budget,
            cap.context_window,
            decision.output_reserve,
            decision.safety_margin,
            self.session_id,
            turn,
            step,
        )
        return _PresendOutcome(
            status=_PresendStatus.FAIL,
            decision=decision,
            estimated=reestimated,
            compacted=True,
            messages=rebuilt,
            reason=f"still {reestimated} > {decision.input_budget} after compaction",
        )

    def _tool_result_chars(self) -> int:
        """当前可见历史里工具结果的累积字符（含 `[seq=N]` 定位前缀与协议包装）。

        用 `fold_surface_nodes` 而不是原始 events：被裁剪/压缩遮蔽的旧结果不再计入
        压力——否则压过一次之后压力永远不降，每 turn 都会再压一遍。口径与
        `ContextBuilder` 同源（`estimate_chars`），也与追踪面板的 `tool_results` 分类
        一致，便于用面板数据对齐阈值。
        """
        return sum(
            estimate_chars([message])
            for _, message in fold_surface_nodes(self._log.events)
            if isinstance(message, ToolResultMessage)
        )

    async def _compact_if_tool_pressure(self, spec: CallSpec, turn: int) -> bool:
        """工具结果相对上次压缩后又新增了一整个阈值，才集中压一次。返回是否真压掉。

        这是"近期结果保留原文、旧信息适时折叠"的触发器：正常追加式历史不碰，只有
        压力线到了才复用现有 `Compactor` 折叠最早的一段。阈值、保留量、摘要生成、
        carried 保护、warm prefix 与持久化全部走 `_maybe_compact` 的既有路径，不新建
        压缩器、不新建存储。

        触发线是"相对基线新增 threshold"，不是"绝对超过 threshold"：压缩后近期
        keep 量仍在视野里，若按绝对线判断会立刻再次触发、反复改写同一批旧结果。
        基线制让每次压的都是新攒出来的旧结果——既不让上下文无界增长，也不按固定
        轮次删结果。摘要失败/收益不足时 `_maybe_compact` 自行放弃并记冷却，基线不动，
        下一 step 再试。
        """
        threshold = self._config.tool_result_compact_chars
        if threshold <= 0:
            return False
        chars = self._tool_result_chars()
        if chars <= self._tr_pressure_baseline + threshold:
            return False
        self._log_context_diagnostic(
            reason="tool_result_pressure",
            counts={
                "tool_result_chars": chars,
                "baseline": self._tr_pressure_baseline,
                "threshold": threshold,
            },
        )
        # 保留量取阈值的一半：全局 compact_keep×max_chars（0.4×300k=120k）比压力阈值
        # （90k）还大，压完仍超线等于白压。用阈值一半保留近期原文，折叠更早的结果。
        keep = max(1, threshold // 2)
        compacted = await self._maybe_compact(
            spec, turn, threshold_override=threshold, keep_override=keep
        )
        if compacted:
            # 压缩后重算基线：被折叠的旧结果已退出视野，剩下的就是新的起算点。
            self._tr_pressure_baseline = self._tool_result_chars()
        return compacted

    def _requirements_projection(self) -> str:
        """从统一任务读 B-1 的 requirements_version/normalized，投影成两行供压缩用。

        只用于**压缩摘要与 carry_protected 的判定上下文**，不进 system prompt，
        因此不改变默认 prompt 行为；没有统一任务/没有要求版本时返回空串，下游
        `current_requirements` 读到 (None, "") 后逐字退回旧行为。格式与
        `task_state.render_task_state` 的 B-1 投影逐字对齐，靠常量对齐、不反向 import。
        """
        if not self._config.context_2_0:
            return ""
        service = self._services.get("unified_task")
        if service is None:
            return ""
        try:
            task = service.current_for_session(self.session_id)  # type: ignore[attr-defined]
        except Exception:
            return ""
        if task is None:
            return ""
        version = getattr(task, "requirements_version", None)
        normalized = getattr(task, "requirements_normalized", None)
        source_seq = getattr(task, "requirements_source_seq", None)
        bits: list[str] = []
        if version is not None:
            head = f"要求版本 v{version}"
            if source_seq is not None:
                head += f"（来源 seq={source_seq}）"
            bits.append(head)
        if normalized:
            bits.append(f"规范化要求（权威摘要）：{normalized}")
        return "\n".join(bits)

    async def _maybe_compact(
        self,
        spec: CallSpec,
        turn: int,
        *,
        force: bool = False,
        threshold_override: int | None = None,
        keep_override: int | None = None,
    ) -> bool:
        """超过阈值就把最早的一段换成摘要。返回是否真的压掉了东西。

        `force=True` 用于"上游已经 400 说装不下"这种情况：跳过阈值与冷却。
        本地估算在这里不构成证据——它按字符算，网关按 token 算，代码类内容
        1 token 能装 3~4 个字符，估得越乐观，差得越远。重试的成本远小于
        整个 turn 失败：后者用户得自己重来一遍，还可能丢中间产出。

        失败一律放弃：摘要没生成出来却遮蔽了原文，等于把历史删了还假装压过。
        此时日志里少一条 compaction 事件，下一轮会再试——比让整个 turn 失败合理。
        """
        compactor_config = self._config
        if self._config.context_2_0:
            # 压缩只针对消息历史，而阈值却是按整个 `max_chars` 算的。Context 2.0 的
            # 任务状态块让 system 变长后，`compact_at * max_chars` 可能永远高于
            # "system 之后真正留给历史的空间"，于是压缩永不触发、只剩裁剪把历史
            # 一刀刀切掉（小窗口下决策/约束因此丢失）。按可用消息预算折算阈值与
            # 保留量；system 很小时与旧口径一致。
            try:
                system_chars = self._system_prompt(spec).chars
                available = self._config.max_chars - system_chars
                if 0 < available < self._config.max_chars:
                    compactor_config = replace(self._config, max_chars=available)
            except Exception:
                compactor_config = self._config
        compactor = _compactor_for(
            compactor_config,
            capability=self._effective_capability(spec),
        )
        if compactor is None:
            return False
        if not force and turn < self._compact_resume_turn:
            return False
        if (
            force
            and self._last_compaction_end_seq is not None
            and self._log.next_seq <= self._last_compaction_end_seq
        ):
            # 距上次压缩没有任何新增事件：重复强制压缩只会重写同一段历史并多花一次调用。
            _LOGGER.info(
                "compaction skipped: no new events since last compaction "
                "(seq=%s session=%s turn=%s)",
                self._last_compaction_end_seq,
                self.session_id,
                turn,
            )
            return False
        nodes = fold_surface_nodes(self._log.events)
        # 压缩摘要里的工具结果也要带 `[seq=N]` 定位前缀：与 `_surface_nodes` 给模型
        # 可见文本标注同理。摘要会淘汰早期原文，若摘要正文里没有 seq，模型压缩后
        # 就失去回查索引——`task_recall` 按 seq 回查时无从下手。标注只改渲染副本。
        nodes = [_annotate_tool_result_seq(node) for node in nodes]
        plan = compactor.plan(
            nodes,
            force=force,
            threshold_override=threshold_override,
            keep_override=keep_override,
            carried_seq=self._visible_summary_seq(),
            carried_start_seq=self._visible_summary_start_seq(),
            # 正文从事件读：裁剪可能已经把摘要节点遮蔽掉了，那时按 seq 在 targets 里
            # 找不到它，新摘要会以为自己是第一次压缩，把旧摘要整段丢掉。
            carried=self._visible_summary_body(),
        )
        if plan is None:
            return False
        # M17：有窗口但预留吃满时，摘要请求自身都装不进窗口——这是配置问题，
        # 不能按"摘要不可用"落冷却（否则用户改了配置也得等几轮才重试）。
        summary_budget = self._summary_budget_decision(spec)
        declared_window = self._effective_capability(spec).context_window
        if not summary_budget.enabled and declared_window is not None and declared_window > 0:
            _LOGGER.warning(
                "compaction skipped: summary request itself does not fit the declared "
                "window (session=%s turn=%s window=%s): %s",
                self.session_id,
                turn,
                declared_window,
                summary_budget.reason,
            )
            return False
        # 当前任务状态（程序维护的核心/动态块）交给摘要器与确定性降级：新事实能否定
        # 过期进展，被替代决定仅作历史；降级摘要也能从已核实状态重建要点。
        task_state_text: str | None = None
        if self._config.context_2_0:
            try:
                self._render_task_state_notes()
            except Exception:
                self._task_state_note = None
                self._task_dynamic_note = None
            parts_state = [
                part for part in (self._task_state_note, self._task_dynamic_note) if part
            ]
            # C3：把当前有效要求投影并进"压缩专用"上下文（不进 system prompt）。摘要
            # 生成器与 carry_protected/降级摘要据此抑制已作废版本的旧方案复活。
            requirements = self._requirements_projection()
            if requirements:
                parts_state.append(requirements)
            task_state_text = "\n\n".join(parts_state) if parts_state else None
        try:
            result = await compactor.summarize(
                plan,
                llm=self._llm,
                spec=spec,
                cancel=self._cancel,
                session_id=self.session_id,
                task_state=task_state_text,
                # warm prefix：用上一轮真实入院的 system 文本作前缀，让摘要调用命中
                # 主对话的 KV 缓存。默认关闭，None 时 summarize 保持旧形状逐字不变。
                system_prefix=(
                    self._admitted_system if self._config.summary_warm_prefix else None
                ),
            )
        except Cancelled:
            raise
        except Exception as exc:
            self._compaction_stats["failed"] += 1
            if isinstance(exc, AgentError) and exc.code is ErrorCode.CONTEXT_OVERFLOW:
                # 摘要请求被网关判为装不下：预算/窗口配置问题，不落冷却，独立 WARNING。
                _LOGGER.warning(
                    "compaction skipped: summary request exceeded the context window "
                    "(session=%s turn=%s window=%s): %s",
                    self.session_id,
                    turn,
                    declared_window,
                    _failure_detail(exc),
                )
                return False
            _LOGGER.warning(
                "compaction skipped: summarizer failed (session=%s turn=%s): %s",
                self.session_id,
                turn,
                _failure_detail(exc),
                exc_info=True,
            )
            self._compact_resume_turn = turn + _COMPACT_COOLDOWN_TURNS
            return False

        # P3-05：摘要调用同样消耗 token，必须进用量账，否则成本归因漏掉整个压缩开销。
        # 只在 provider 真的报了用量时记录：`Usage()` 全 0 的调用若也 `record`，会把
        # `last_prompt_tokens`（发前估算的真实锚点）重置成 0 并虚增调用次数。
        if result.usage.total() > 0:
            self._meter.record(result.usage)

        # 机器校验：上一份摘要里"未完成"与"关键决定"的条目，新摘要必须继承。
        # 模型读到的只是一段文字，它没有"这件事真的结束了"的证据，所以很容易把
        # 没做完的写成进展——而这条丢失在日志里看不出来，只表现为任务永远不被捡起。
        # Context 2.0 把保护范围从【未完成】扩到【关键决定】（被替代的旧方案、硬约束）。
        previous_body = self._visible_summary_body() if self._config.context_2_0 else None
        if previous_body is not None:
            summary, restored = carry_protected(
                previous_body,
                result.summary,
                context_text=task_state_text or "",
            )
        else:
            summary, restored = carry_unfinished(previous_body, result.summary)
        if restored:
            _LOGGER.warning(
                "compaction restored %d protected items (session=%s turn=%s): %s",
                len(restored),
                self.session_id,
                turn,
                "；".join(restored[:3]),
            )

        # 收益不足就放弃：摘要和原文差不多长时，压缩只是把历史重写了一遍，
        # 不仅没省上下文，还多花一次调用、多丢一次细节。等历史再长一点再压。
        if len(summary) > plan.before_chars * _COMPACT_MIN_GAIN:
            _LOGGER.info(
                "compaction skipped: summary %d chars vs source %d (session=%s turn=%s)",
                len(summary),
                plan.before_chars,
                self.session_id,
                turn,
            )
            self._compact_resume_turn = turn + _COMPACT_COOLDOWN_TURNS
            return False

        if result.degraded:
            self._compaction_stats["degraded"] += 1
        else:
            self._compaction_stats["success"] += 1
        event = self._log.compaction(
            summary,
            start_seq=plan.start_seq,
            end_seq=plan.end_seq,
            before_chars=plan.before_chars,
            model=spec.model,
            provider=spec.provider,
            usage=result.usage,
            task_id=(self._task_memory.current_task_id if self._config.context_2_0 else None),
            degraded=result.degraded,
        )
        self._last_compaction_end_seq = self._log.next_seq
        await self._log.flush(durable=True)
        if result.degraded:
            degrade_reason = result.degraded_reason or "max_tokens"
            _LOGGER.warning(
                "compaction degraded to a deterministic summary after summarizer %s "
                "(session=%s turn=%s before_chars=%s after_chars=%s)",
                degrade_reason,
                self.session_id,
                turn,
                plan.before_chars,
                event.data.get("after_chars"),
            )
            recorded_after = event.data.get("after_chars")
            after_chars = recorded_after if isinstance(recorded_after, int) else len(summary)
            self._log_context_diagnostic(
                reason="compaction_degraded",
                counts={
                    "before_chars": int(plan.before_chars),
                    "after_chars": after_chars,
                    "units": int(plan.units),
                },
                notes=[
                    f"reason={degrade_reason}; deterministic summary used (no extra model call)"
                ],
            )
        after = event.data.get("after_chars")
        await self._bus.emit(
            EVENT_COMPACTED,
            Compacted(
                turn=turn,
                units=plan.units,
                before_chars=plan.before_chars,
                after_chars=after if isinstance(after, int) else len(summary),
            ),
        )
        return True

    async def _enter_step(self, turn: int, step: int, texts: Sequence[str]) -> StepGate:
        """问一次 `agent/pre-step`：这一步能不能进。

        这是 dsh 的七个 stage 里唯一的**前置闸门**。没有它，唯一能拦住 loop 的是
        `max_steps`——一个事后才知道的预算，而不是"现在不该继续"的判断。

        拒绝用抛异常表示（`ToolError` / `AgentError` 会带上自己的错误码），改写用
        返回值表示（`StepGate.notes` 进 system）。没有监听者时它是一次空遍历，
        所以这个插口对现有路径零成本。
        """
        gate = StepGate(session_id=self.session_id, turn=turn, step=step, texts=tuple(texts))
        try:
            staged = await self._bus.waterfall(EVENT_AGENT_PRE_STEP, gate)
        except Cancelled:
            raise
        except Exception as exc:
            # 任何异常都是"不许进"。这不是把错误吞掉：原因原样写进 `turn/end`，
            # 人能看到是谁拒绝的、为什么。
            raise _StepBlocked(_step_blocked(step, exc)) from exc
        if not isinstance(staged, StepGate):
            raise _StepBlocked(
                _step_blocked(
                    step, TypeError(f"{EVENT_AGENT_PRE_STEP} 返回了 {type(staged).__name__}")
                )
            )
        return staged

    async def _turn_stop_gate(
        self, turn: int, step: int, *, finish: FinishReason, tool_calls: int
    ) -> TurnStopGate:
        """问一次 `agent/turn-stopping`：这一步之后 turn 该不该结束。

        与 `_enter_step` 刻意相反的三处，都是同一个理由——**失败时退回旧行为**：

        1. 异常 **fail-open**：`_enter_step` 抛异常是"不许进"（拒绝有语义），而这里
           策略崩了只能是"跟以前一样，模型说完就结束"。把故障变成"永不结束"会让
           所有会话在同一个坏 handler 上一起卡死，代价远大于忽略一次判定。
        2. 返回值类型不对同样 fail-open，而不是像 pre-step 那样判 `BLOCKED`：
           类型错的 handler 和崩掉的 handler 是同一类故障。
        3. `Cancelled` 必须原样上抛。它是 `BaseException`，`except Exception` 本来
           也吞不掉它；这里显式写出来是给下一个改这段的人看的——取消优先于任何策略。

        没有监听者时 `waterfall` 只做一次空遍历并原样返回载荷，`decision` 是默认的
        `CONTINUE`，于是插口没接线时这条路径的行为与它不存在时逐字相同。
        """
        gate = TurnStopGate(
            session_id=self.session_id,
            turn=turn,
            step=step,
            tool_calls=tool_calls,
            finish=str(finish),
        )
        try:
            staged = await self._bus.waterfall(EVENT_AGENT_TURN_STOPPING, gate)
        except Cancelled:
            raise
        except Exception:
            _LOGGER.warning(
                "turn-stopping handler failed, keeping model-reported completion "
                "(session=%s turn=%s step=%s)",
                self.session_id,
                turn,
                step,
                exc_info=True,
            )
            return gate
        if not isinstance(staged, TurnStopGate):
            _LOGGER.warning(
                "turn-stopping returned %s instead of TurnStopGate, keeping model-reported "
                "completion (session=%s turn=%s step=%s)",
                type(staged).__name__,
                self.session_id,
                turn,
                step,
            )
            return gate
        return staged

    def _tool_specs(self) -> list[ToolSchema]:
        """这一轮发给模型的工具集。

        经过 `sources` 依次收窄：技能可以声明"我只需要这几个工具"，激活它之后
        工具数组就变小了——省下的是每一轮都要重发的 schema token，不是一次性的。
        收窄只按名字做交集，任何来源都不可能凭空加出一个不存在的工具。
        """
        specs = self._executor.registry.schemas()
        allowed = [spec.name for spec in specs]
        for source in self._sources:
            allowed = source.filter_tools(allowed)
        keep = set(allowed)
        return [spec for spec in specs if spec.name in keep]

    # 小窗口精简工具定义时的保留优先级：先保任务执行必需与安全相关工具，世界/扩展
    # 类工具靠后。只影响“这一轮声明哪些工具给模型”，权限链与执行器策略不变。
    _TOOL_PRIORITY: tuple[str, ...] = (
        "read_file",
        "write_file",
        "edit_file",
        "list_dir",
        "get_goal",
        "update_goal",
        "glob",
        "grep",
        "shell",
        "shell_output",
        "shell_kill",
        "todo_write",
        "task_recall",
        "task_note",
        "task",
    )

    def _fit_tool_specs(
        self,
        specs: list[ToolSchema],
        spec: CallSpec,
        messages: Sequence[Message],
    ) -> list[ToolSchema]:
        """把工具 schema 压进声明的输入预算（Context 2.0 小窗口按需精简）。

        为什么必须做：全部工具 schema 的固定开销在 8K 窗口下可能超过整个输入预算，
        不精简的话任何任务都无法发出（除非删工具定义，那会改变产品能力）。这里在
        **每次请求前**按当前消息实际占用算出剩余额度，按优先级保留必要工具；被精简
        的工具不会出现在本次请求的工具声明里（模型不会误以为自己能调），执行器的
        权限策略与白名单完全不受影响。未声明窗口（预算未启用）时原样返回。
        """
        if not self._config.context_2_0 or not specs:
            return specs
        decision = self._input_budget_decision(spec)
        if not decision.enabled:
            # 未声明窗口时不做 token 裁剪；发现模式（大工具集）仍按注册元数据选择声明集合。
            if not self._discovery_active(len(specs)):
                return specs
            fitted = self._discovery_select(specs)
            return fitted
        parts = self._meter.estimate_parts(messages, specs)
        tool_tokens = int(parts.get("tools", 0))
        message_tokens = sum(int(v) for k, v in parts.items() if k != "tools")
        # 预留少量余量给 provider 模板/工具调用包裹，避免刚好卡在边界。
        reserve = max(64, min(256, decision.input_budget // 20))
        allowance = decision.input_budget - message_tokens - reserve
        if allowance <= 0:
            # 消息本身已占满预算：不声明工具也装不下，交给发前闸门明确报预算不足。
            self._log_context_diagnostic(
                reason="tools_trimmed",
                counts={
                    "tools_total": len(specs),
                    "tools_sent": 0,
                    "tool_tokens_total": tool_tokens,
                    "tool_tokens_sent": 0,
                    "message_tokens": message_tokens,
                    "discovery_mode": 0,
                },
                budget={"input_budget": decision.input_budget, "allowance": 0},
                notes=["no room for tool schemas; message alone exceeds input budget"],
            )
            return []
        discovery = self._discovery_active(len(specs))
        if not discovery and tool_tokens <= allowance:
            return specs
        pool = self._discovery_select(specs) if discovery else specs
        by_name = {tool.name: tool for tool in pool}
        order_key = self._tool_order_key()
        ordered_names = sorted(
            (tool.name for tool in pool),
            key=lambda name: order_key(name),
        )
        # 紧预算下先保"说了要给"的集合，避免被逐 step 增长的对话历史挤掉：
        # 发现模式常驻 tool_search/tool_load（否则模型无法继续发现）；活跃 Goal 的
        # update_goal/get_goal（收尾必需）；已 tool_load 的工具（已承诺下一次提供定义）。
        must_have: list[str] = []
        if discovery:
            must_have.extend(name for name in ("tool_search", "tool_load") if name in by_name)
        goal = self._goal.get()
        if goal is not None and not getattr(goal, "finished", False):
            must_have.extend(name for name in ("update_goal", "get_goal") if name in by_name)
        if discovery:
            must_have.extend(name for name in sorted(self._loaded_tools) if name in by_name)
        must_have = list(dict.fromkeys(must_have))
        must_set = set(must_have)
        ordered = must_have + [name for name in ordered_names if name not in must_set]
        chosen: dict[str, int] = {}
        used = 0
        for name in ordered:
            tool = by_name[name]
            cost = int(self._meter.estimate_parts([], [tool]).get("tools", 0))
            if used + cost > allowance:
                continue
            chosen[name] = cost
            used += cost
        fitted = [tool for tool in pool if tool.name in chosen]
        omitted = [tool.name for tool in pool if tool.name not in chosen]
        catalog_chars = 0
        if discovery:
            resident_names = {tool.name for tool in pool}
            rest = [
                tool
                for tool in specs
                if tool.name not in resident_names and tool.name not in self._loaded_tools
            ]
            catalog_chars = len(self._tool_catalog_text(rest, already=set()))
        self._log_context_diagnostic(
            reason="tools_trimmed",
            counts={
                "tools_total": len(specs),
                "tools_pool": len(pool),
                "tools_sent": len(fitted),
                "tool_tokens_total": int(self._meter.estimate_parts([], specs).get("tools", 0)),
                "tool_tokens_sent": used,
                "message_tokens": message_tokens,
                "catalog_chars": catalog_chars,
                "discovery_mode": 1 if discovery else 0,
            },
            budget={"input_budget": decision.input_budget, "allowance": allowance},
            notes=[
                f"omitted={','.join(omitted[:12])}",
                f"loaded={','.join(sorted(self._loaded_tools)) or '-'}",
            ],
        )
        return fitted

    # —— 轻量工具发现/按需加载（Context 2.0）——

    def _discovery_active(self, total_tools: int) -> bool:
        return bool(
            self._config.context_2_0
            and self._config.tool_discovery
            and total_tools > max(1, int(self._config.tool_discovery_threshold))
        )

    def _tool_order_key(self) -> Callable[[str], tuple[int, int, str]]:
        """按注册元数据（priority/always_visible）排序，核心不维护具体产品工具名清单。"""

        def key(name: str) -> tuple[int, int, str]:
            definition = self._executor.registry.get(name)
            if definition is not None:
                return (
                    0 if definition.always_visible else 2,
                    int(definition.priority),
                    name,
                )
            if name in self._TOOL_PRIORITY:
                return (1, self._TOOL_PRIORITY.index(name), name)
            return (3, 50, name)

        return key

    def _discovery_select(self, specs: list[ToolSchema]) -> list[ToolSchema]:
        """发现模式下的声明候选：常驻工具 + 已加载工具（实时按注册表过滤）。"""
        available = {tool.name: tool for tool in specs}
        selected: set[str] = set()
        for definition in self._executor.registry.catalog():
            if definition.name in available and definition.always_visible:
                selected.add(definition.name)
        # 已加载集合可能含被卸载/撤销的工具：每次请求按当前注册表重新过滤。
        for name in sorted(self._loaded_tools):
            if name in available and self._executor.registry.get(name) is not None:
                selected.add(name)
        goal = self._goal.get()
        if goal is not None and not getattr(goal, "finished", False):
            for name in ("get_goal", "update_goal"):
                if name in available:
                    selected.add(name)
        if not selected:
            # 极端情况下（测试直接传入非注册 schema）：保底给优先级表内的常驻工具。
            selected = {name for name in self._TOOL_PRIORITY if name in available}
        return [tool for tool in specs if tool.name in selected]

    def _tool_catalog_source(self) -> SourceBlock | None:
        """发现模式下注入 system 的轻量能力目录（按能力分组、只列工具名，不是完整定义）。

        没有它模型不知道"还有哪些能力可发现"；有它但不能无界膨胀——按组聚合工具名，
        完整描述留在注册中心按需检索。关闭按需加载时不注入，旧路径提示词逐字不变。
        """
        if not self._config.context_2_0 or not self._config.tool_discovery:
            return None
        try:
            specs = self._tool_specs()
        except Exception:
            return None
        if not self._discovery_active(len(specs)):
            return None
        resident_names = {tool.name for tool in self._discovery_select(specs)}
        rest = [
            tool
            for tool in specs
            if tool.name not in resident_names and tool.name not in self._loaded_tools
        ]
        if not rest:
            return None
        body = self._tool_catalog_text(rest, already=set())
        if not body:
            return None
        return SourceBlock(
            name="tool_catalog",
            title="可用工具能力目录（按需加载：先用 tool_search 查找，再用 tool_load 加载完整参数定义）",
            body=body,
        )

    # L0 初始能力目录：7 个语义能力域，只给"能力范围"，不枚举全部非常驻工具。
    # 每个域用 (category 命中集, world 命中集, 工具名前缀) 描述，按已注册工具的元数据
    # 动态归类——新工具只要命中任一规则即自动归入，未命中的进"其他能力"兜底域。
    # 这样目录体积只与"域的数量"相关，不随工具数量线性膨胀。
    _CATALOG_DOMAINS: ClassVar[
        tuple[tuple[str, frozenset[str], frozenset[str], tuple[str, ...]], ...]
    ] = (
        ("文件与代码", frozenset({"files", "search_files"}), frozenset(), ()),
        ("命令执行", frozenset({"shell"}), frozenset(), ()),
        (
            "任务规划与子代理",
            frozenset({"planning", "plan", "delegation", "goal"}),
            frozenset(),
            (),
        ),
        ("记忆与历史", frozenset({"task_memory", "memory", "experience"}), frozenset(), ()),
        ("网络与信息检索", frozenset(), frozenset({"web", "news"}), ()),
        ("定时与主动任务", frozenset(), frozenset(), ("reminder_", "heartbeat_")),
        (
            "设备与外部服务",
            frozenset(),
            frozenset({"mobile", "home", "music", "computer"}),
            ("chart_", "diagram_", "install_"),
        ),
    )
    # 域内工具数超过阈值时只给计数 + tool_search 提示，不逐个列名。
    _CATALOG_DOMAIN_LIST_LIMIT: ClassVar[int] = 8

    def _tool_group_meta(self) -> dict[str, tuple[str, str]]:
        """name -> (category, world)，供能力目录分组。取不到元数据时回退到 general。"""
        meta: dict[str, tuple[str, str]] = {}
        try:
            for definition in self._executor.registry.catalog():
                meta[definition.name] = (definition.category, definition.world or "")
        except Exception:
            pass
        return meta

    def _tool_catalog_text(self, specs: Sequence[ToolSchema], *, already: set[str]) -> str:
        """L0 轻量能力目录（有界）：只列 7 个语义能力域 + 发现入口，不枚举全部工具。

        每个域按已注册工具的 category/world/前缀动态归类。关键能力域（任务规划与子代理、
        记忆与历史、文件与代码、命令执行）域内工具数少时显式列名以保证可发现；长尾域
        （设备与外部服务等）工具多时只给计数。完整描述与参数留在注册中心，按需经
        tool_search 检索、tool_load 加载。目录体积只与域数量相关，不随工具数线性膨胀。
        """
        meta = self._tool_group_meta()
        buckets: dict[str, list[str]] = {label: [] for label, _, _, _ in self._CATALOG_DOMAINS}
        other: list[str] = []
        for tool in sorted(specs, key=lambda item: item.name):
            if tool.name in already:
                continue
            category, world = meta.get(tool.name, ("general", ""))
            domain = self._domain_of(tool.name, category, world)
            if domain is None:
                other.append(tool.name)
            else:
                buckets[domain].append(tool.name)

        lines: list[str] = []
        for label, _, _, _ in self._CATALOG_DOMAINS:
            names = buckets[label]
            if not names:
                continue
            if len(names) > self._CATALOG_DOMAIN_LIST_LIMIT:
                lines.append(f"- {label}（{len(names)} 项）：用 tool_search 检索")
            else:
                lines.append(f"- {label}：{'、'.join(names)}")
        if other:
            lines.append(f"- 其他能力（{len(other)} 项）：用 tool_search 检索")
        return "\n".join(lines)

    @classmethod
    def _domain_of(cls, name: str, category: str, world: str) -> str | None:
        """把一个工具归到 7 个语义域之一；未命中返回 None（进兜底域）。"""
        for label, categories, worlds, prefixes in cls._CATALOG_DOMAINS:
            if category in categories or (world and world in worlds):
                return label
            if prefixes and name.startswith(prefixes):
                return label
        return None

    def _tool_discover(
        self, *, query: str = "", limit: int = 8, auto_load: bool = False
    ) -> dict[str, object]:
        """`tool_search` 的服务端实现：按注册元数据有界搜索，不泄露未注册工具。

        auto_load 开启时（L1→L2 合并）：精确工具名命中、或命中数很少（高度确定）时，
        直接加载完整 schema，省去一次 tool_load 往返；命中多时保持显式加载，不误加载。
        """
        if not (self._config.context_2_0 and self._config.tool_discovery):
            return {
                "content": "工具发现未启用（按需加载开关关闭）。",
                "is_error": True,
                "code": "TOOL_BLOCKED",
            }
        self._discovery_query_count += 1
        catalog = [
            definition
            for definition in self._executor.registry.catalog()
            if definition.name not in ("tool_search", "tool_load")
        ]
        allowed = set(self._tool_specs_by_names())
        catalog = [item for item in catalog if item.name in allowed]
        terms = [part for part in re.split(r"[\s,，、]+", (query or "").strip().lower()) if part]
        scored: list[tuple[int, int, int, ToolDefinition]] = []
        for definition in catalog:
            haystack = " ".join(
                [
                    definition.name,
                    definition.category,
                    definition.description,
                ]
            ).lower()
            if terms:
                hits = sum(1 for term in terms if term in haystack)
                if hits == 0:
                    continue
            else:
                hits = 1
            scored.append(
                (
                    -hits,
                    0 if definition.always_visible else 1,
                    int(definition.priority),
                    definition,
                )
            )
        scored.sort(key=lambda item: (item[0], item[1], item[2], item[3].name))
        limit = max(1, min(int(limit), 20))
        picked = [item[3] for item in scored[:limit]]
        loaded = sorted(name for name in self._loaded_tools if name in allowed)
        always = sorted(item.name for item in catalog if item.always_visible)
        if not picked:
            content = (
                f"没有找到匹配 {query!r} 的工具能力；可以换关键词再搜，或直接说明你需要做什么。"
                f"（当前会话共 {len(catalog)} 个可发现能力）"
            )
            return {
                "content": content,
                "is_error": False,
                "value": {"matches": [], "total": len(catalog), "query": query},
            }
        # L1→L2 合并：明确指定工具名，或高度确定（命中很少）时直接加载完整 schema，
        # 省去一次 tool_load 往返。命中多时保持显式加载，避免误加载一批工具。
        auto_names: list[str] = []
        normalized = re.sub(r"[\s_]+", "", (query or "").lower())
        exact = [
            item.name
            for item in picked
            if re.sub(r"[\s_]+", "", item.name.lower()) == normalized and normalized
        ]
        if exact:
            auto_names = exact[:1]
        elif auto_load and len(picked) <= 3:
            auto_names = [item.name for item in picked if not item.always_visible]
        newly_loaded: list[str] = []
        if auto_names:
            newly_loaded, _ = self._apply_load(auto_names)
            loaded = sorted(name for name in self._loaded_tools if name in allowed)

        lines = [
            f"找到 {len(picked)} 个能力（共 {len(catalog)} 个；用 tool_load 加载完整参数定义）："
        ]
        for item in picked:
            mark = "已加载" if item.name in self._loaded_tools else "按需加载"
            desc = " ".join((item.description or "").split())[:120]
            lines.append(f"- {item.name} [{item.category}/{mark}]: {desc}")
        if newly_loaded:
            lines.append(
                f"已自动加载完整参数定义：{', '.join(newly_loaded)}（下一次请求可直接调用）；"
                "仍可继续 tool_search 探索其他能力。"
            )
        if always:
            lines.append("常驻已可用：" + ", ".join(always[:20]))
        if loaded:
            lines.append("已加载：" + ", ".join(loaded))
        return {
            "content": "\n".join(lines),
            "is_error": False,
            "value": {
                "matches": [item.name for item in picked],
                "total": len(catalog),
                "query": query,
                "loaded": loaded,
                "auto_loaded": newly_loaded,
            },
        }

    def _apply_load(self, requested: Sequence[str]) -> tuple[list[str], list[str]]:
        """把工具名加入 `_loaded_tools`。返回 (loaded, missing)，供 tool_load 与搜索即加载共用。

        只接受已注册、当前允许声明、且非发现入口自身的名字；同名冲突/卸载会立刻从集合剔除。
        执行权限不在此改变——加载只是"下一次请求提供完整 schema"，执行仍逐次走 Security 审批。
        """
        allowed = set(self._tool_specs_by_names())
        loaded: list[str] = []
        missing: list[str] = []
        for name in requested:
            if name in ("tool_search", "tool_load"):
                missing.append(name)
                continue
            definition = self._executor.registry.get(name)
            if definition is None or name not in allowed:
                missing.append(name)
                continue
            self._loaded_tools.add(name)
            loaded.append(name)
        # 同名冲突/卸载：`loaded` 中已被卸载或不再允许的工具立刻从集合剔除。
        self._loaded_tools = {
            name
            for name in self._loaded_tools
            if self._executor.registry.get(name) is not None and name in allowed
        }
        return loaded, missing

    def _tool_load(self, *, names: Sequence[str] | None = None) -> dict[str, object]:
        """`tool_load` 的服务端实现：把存在的工具加入下一次请求的完整定义集合。"""
        if not (self._config.context_2_0 and self._config.tool_discovery):
            return {
                "content": "工具按需加载未启用（发现开关关闭）。",
                "is_error": True,
                "code": "TOOL_BLOCKED",
            }
        requested = [str(name).strip() for name in (names or []) if str(name).strip()]
        if not requested:
            return {
                "content": "tool_load 需要至少一个工具名（先用 tool_search 查找）。",
                "is_error": True,
                "code": "TOOL_INVALID_ARGUMENTS",
            }
        loaded, missing = self._apply_load(requested[:12])
        if not loaded:
            return {
                "content": (
                    "没有加载任何工具："
                    + ", ".join(missing)
                    + " 不存在、已卸载或当前未授权声明；可用 tool_search 重新查找。"
                ),
                "is_error": True,
                "code": "TOOL_NOT_FOUND",
                "value": {"loaded": [], "missing": missing},
            }
        parts = [f"已加载：{', '.join(loaded)}（下一次请求起提供完整参数定义）"]
        if missing:
            parts.append(f"未加载：{', '.join(missing)}（不存在、已卸载或未授权）")
        return {
            "content": "；".join(parts),
            "is_error": False,
            "value": {
                "loaded": loaded,
                "missing": missing,
                "all_loaded": sorted(self._loaded_tools),
            },
        }

    def _tool_specs_by_names(self) -> list[str]:
        """经过技能等来源收窄后本次会话允许声明的工具名。"""
        names = list(self._executor.registry.names)
        for source in self._sources:
            names = source.filter_tools(names)
        return names

    async def _drive(self, turn: int, spec: CallSpec, texts: Sequence[str]) -> TurnResult:
        tool_specs = self._tool_specs()
        usage = Usage()
        parts: list[str] = []
        interrupted = False
        # 一个 turn 只降级一次。不加这个开关，"压完还是超"会变成一个无限循环：
        # 摘要每次都要花一次调用，而上下文再也短不下去，用户端表现为卡死。
        overflow_retried = False
        # 发前压缩是否已经试过（本 turn 一次）。与 `overflow_retried` **刻意分开**：
        # 前者是"我算出来要压"，后者是"上游已经打回了"，两者的证据强度完全不同，
        # 混用一个开关会让 400 兜底路径在发前压过一次之后就失效。
        presend_compacted = False

        try:
            while self._steps < self._config.max_steps:
                step = self._steps + 1
                # —— 整轮总时限 ——
                # 位置是刻意的：**`_enter_step` 与 `step_start` 之前**。此刻这一步
                # 还没有开始，所以"不进入新步"不留任何悬挂状态——不存在
                # `step/start` 没有对应 `step/end` 的半个 step（DEC-003 §6.2）。
                # 放到循环末尾或工具之后再检查，就会在已经开了 start 的步上返回，
                # 那种情况只能补一个语义可疑的 `step_end`，日志从此对不上。
                if self._turn_deadline is not None and time.monotonic() > self._turn_deadline:
                    # 取消优先（DEC-003 §4.3）：同一刻既超时又已被取消时，用户意志
                    # 压过时限，结果是 `aborted` 而不是 `TURN_TIMEOUT`。
                    # 这里不会留下半个 step：`raise_if_cancelled` 抛出的 `Cancelled`
                    # 由 `_drive` 最外层的 `except Cancelled` 收成 `ABORTED`。
                    self._cancel.raise_if_cancelled()
                    return TurnResult(
                        turn=turn,
                        reason=TurnEndReason.BLOCKED,
                        steps=self._steps,
                        text="".join(parts),
                        usage=usage,
                        error={
                            "code": str(ErrorCode.TURN_TIMEOUT),
                            "message": (
                                f"turn exceeded {self._config.turn_timeout_s}s "
                                f"(steps={self._steps})"
                            ),
                        },
                    )
                # 先问一次"这一步能不能进"。注意 `self._steps` 在这里**还没加**：
                # 被拒绝时这个 turn 的步数如实是 0，而不是"进来过但什么都没做"。
                try:
                    gate = await self._enter_step(turn, step, texts)
                except _StepBlocked as blocked:
                    return TurnResult(
                        turn=turn,
                        reason=TurnEndReason.BLOCKED,
                        steps=self._steps,
                        text="".join(parts),
                        usage=usage,
                        error=blocked.error,
                    )
                self._steps = step
                # 合并而不是覆盖：`gate.notes` 是 pre-step 钩子对本步的要求，
                # `_turn_stop_notes` 是上一步 turn-stopping 判定 NUDGE 时留下的提醒。
                # 后者用完即清——它只对"被推回来的这一步"有效。
                self._step_notes = (*gate.notes, *self._turn_stop_notes)
                self._turn_stop_notes = ()
                self._log.step_start(turn, step)
                await self._bus.emit(EVENT_STEP_START, StepStarted(turn=turn, step=step))

                for item in self._inbox.claim_step():
                    self._admit(item)

                messages = self._messages(spec)
                step_specs = self._fit_tool_specs(tool_specs, spec, messages)
                # —— 发前闸门（C1-B，M13）——
                # 顺序是 `_messages → 有效输入预算判定 → 必要时强制压 → 重建并重估
                # → build_request`。压完必须重新装配并**再次估算**（T06），否则压得
                # 不够也会被当成"已处理"；压后仍超只记 WARNING 并照发（D5），不在
                # 这里终止 turn。未声明窗口时闸门返回 SKIP 且不调用 `estimate`，
                # 默认路径零成本。`presend_compacted` 先置位：本 turn 只压一次。
                # Context 2.0：每一步都做发前预算判定（turn 内后续步追加的工具结果也会把请求
                # 推过预算）；强制压缩仍限制为本 turn 最多一次——压过仍装不下就不再压，交给下面
                # 的 FAIL 分支。旧行为（Context 2.0 关闭）保持不变：仍只在本 turn 第一步判定一次。
                if not presend_compacted or self._config.context_2_0:
                    outcome = await self._presend_gate(
                        spec,
                        messages,
                        step_specs,
                        turn=turn,
                        step=step,
                        allow_compact=not presend_compacted,
                    )
                    if self._config.context_2_0:
                        if outcome.compacted:
                            presend_compacted = True
                    else:
                        presend_compacted = True
                    if outcome.messages is not None:
                        messages = outcome.messages
                    if (
                        outcome.status is _PresendStatus.FAIL
                        and self._config.context_2_0
                        and outcome.decision is not None
                    ):
                        # Context 2.0：装不下时发送前明确失败，禁止静默丢弃或把超预算请求
                        # 发出去赌 400。估算值、预算与原因都写进错误与诊断。
                        cap = self._effective_capability(spec)
                        estimated = int(outcome.estimated or 0)
                        decision = outcome.decision
                        over_by = max(0, estimated - int(decision.input_budget))
                        self._log.step_end(turn, step, finish="error")
                        self._log_context_diagnostic(
                            reason="budget_exceeded_before_send",
                            counts={
                                "estimated_input": estimated,
                                "messages": len(messages),
                                "tools": len(step_specs),
                            },
                            budget={
                                "input_budget": decision.input_budget,
                                "output_reserve": decision.output_reserve,
                                "safety_margin": decision.safety_margin,
                                "window": cap.context_window,
                            },
                            notes=[str(outcome.reason or "")],
                        )
                        return TurnResult(
                            turn=turn,
                            reason=TurnEndReason.ERROR,
                            steps=step,
                            text="".join(parts),
                            usage=usage,
                            error={
                                "code": str(ErrorCode.CONTEXT_OVERFLOW),
                                "message": (
                                    "上下文预算不足，请求未发送：估算输入 "
                                    f"{estimated} tokens 超过有效输入预算 "
                                    f"{decision.input_budget}（窗口 "
                                    f"{cap.context_window}，输出预留 "
                                    f"{decision.output_reserve}，安全余量 "
                                    f"{decision.safety_margin}；{outcome.reason}）。"
                                    f"缺口约 {over_by} tokens；缩小方向：减少本轮工具声明、"
                                    f"压缩更早历史、或缩短本轮输入后重试"
                                ),
                            },
                        )
                # 追踪身份在这里生成：它随 LlmRequest 一路走到 Provider 最终发送点，
                # 保证记录的是实际 body，而不是 Context Builder 的中间产物。
                sections = tuple(
                    LlmTraceSection(
                        key=part.key,
                        title=part.title,
                        body=part.body,
                        chars=part.chars,
                        priority=part.priority,
                    )
                    for part in (self._last_prompt.parts if self._last_prompt is not None else ())
                )
                trace_ctx = LlmTraceContext(
                    request_id=new_llm_request_id(),
                    session_id=self.session_id,
                    turn_id=turn,
                    step_id=step,
                    task_id=(
                        self._task_memory.current_task_id if self._config.context_2_0 else None
                    ),
                    agent_role=self._trace_role,
                    parent_session_id=self._trace_parent_session,
                    source="agent_loop",
                    provider=spec.provider,
                    attempt=1,
                    retry_group=f"rg_{secrets.token_hex(6)}",
                    discovery_queries=self._discovery_query_count,
                    sections=sections,
                    notify=self._trace_notify,
                )
                request = self._llm.build_request(
                    spec,
                    messages,
                    step_specs,
                    session_id=self.session_id,
                    trace_context=trace_ctx,
                )

                async def _trace_attempt(attempt: int, ctx: LlmTraceContext = trace_ctx) -> None:
                    # 每次真正的 HTTP 请求一个新 id：重试不能复用同一 id，否则 detail/raw
                    # 只能取到第一条，前端也会因重复 key 错乱。attempt 与 retry_group 保留
                    # 归因关系（同一逻辑请求的多次物理请求）。
                    if attempt > 1:
                        ctx.request_id = new_llm_request_id()
                    ctx.attempt = attempt

                chunks: list[StreamChunk] = []
                try:
                    opener = functools.partial(
                        self._llm.adapter_for(spec.provider).stream,
                        request,
                        cancel=self._cancel,
                    )
                    async for chunk in stream_with_retry(
                        opener,
                        self._config.retry,
                        cancel=self._cancel,
                        on_retry=functools.partial(self._on_retry, turn=turn, step=step),
                        on_attempt=_trace_attempt,
                    ):
                        chunks.append(chunk)
                        await self._bus.emit(
                            EVENT_CHUNK, ChunkEmitted(turn=turn, step=step, chunk=chunk)
                        )
                except Cancelled:
                    self._persist_partial(chunks, turn, step, spec, FinishReason.ABORTED)
                    self._log.step_end(turn, step, finish="aborted")
                    raise
                except AgentError as exc:
                    self._persist_partial(chunks, turn, step, spec, FinishReason.ERROR)
                    self._log.step_end(turn, step, finish="error")
                    # 装不下不是任务失败，是"该腾地方了"。这一步没有任何可用产出，
                    # 压缩后重来一次比让用户手动重开一个会话划算得多。
                    if (
                        exc.code == ErrorCode.CONTEXT_OVERFLOW
                        and not overflow_retried
                        and self._config.compaction
                    ):
                        overflow_retried = True
                        _LOGGER.warning(
                            "context overflow at step %s, compacting and retrying (session=%s)",
                            step,
                            self.session_id,
                        )
                        if await self._maybe_compact(spec, turn, force=True):
                            continue
                    return TurnResult(
                        turn=turn,
                        reason=TurnEndReason.ERROR,
                        steps=step,
                        text="".join(parts),
                        usage=usage,
                        error=exc.to_json(),
                    )

                try:
                    folded = fold_chunks(chunks)
                except AgentError as exc:
                    # 流协议违规（例如 usage 迟到）。已收到的 chunk 不作数：
                    # 写一条 interrupted 消息，让下一轮知道这次没有产出。
                    self._log.step_end(turn, step, finish="error")
                    return TurnResult(
                        turn=turn,
                        reason=TurnEndReason.ERROR,
                        steps=step,
                        text="".join(parts),
                        usage=usage,
                        error=exc.to_json(),
                    )

                if folded.usage is not None:
                    usage = usage + folded.usage
                    # 单步用量同时是 `estimate` 的锚点：真实 prompt tokens 比任何字符
                    # 启发式都可信，下一次发前检查取两者的大者。
                    self._meter.record(folded.usage)
                self._log.assistant_message(
                    folded.message, usage=folded.usage, model=spec.model, provider=spec.provider
                )
                parts.append(folded.message.text)
                await self._bus.emit(
                    EVENT_ASSISTANT,
                    AssistantEmitted(
                        turn=turn, step=step, message=folded.message, usage=folded.usage
                    ),
                )

                if folded.finish is FinishReason.ERROR:
                    self._log.step_end(turn, step, finish="error")
                    error = folded.error.model_dump() if folded.error else None
                    return TurnResult(
                        turn=turn,
                        reason=TurnEndReason.ERROR,
                        steps=step,
                        text="".join(parts),
                        usage=usage,
                        error=error
                        or {"code": str(ErrorCode.LLM_BAD_RESPONSE), "message": "llm error"},
                    )

                calls = folded.message.tool_calls
                if folded.finish is FinishReason.MAX_TOKENS and not calls:
                    self._log.step_end(turn, step, finish="max_tokens")
                    return TurnResult(
                        turn=turn,
                        reason=TurnEndReason.MAX_TOKENS,
                        steps=step,
                        text="".join(parts),
                        usage=usage,
                        interrupted=True,
                    )

                # 结束判定：这一步之后，turn 该不该结束？
                #
                # 放在 `if not calls:` **之前**，因为它问的正是"模型想收工的这一刻"，
                # 而"这一步有没有工具调用"是判定的**输入**（`tool_calls`），不是前提。
                # 零监听者时 `waterfall` 原样返回载荷，decision 是默认的 `CONTINUE`，
                # 于是下面走的就是原来那一条：行为逐字不变。
                stop = await self._turn_stop_gate(
                    turn, step, finish=folded.finish, tool_calls=len(calls)
                )

                if not calls:
                    self._log.step_end(turn, step, finish=str(folded.finish))
                    if stop.decision is TurnStopDecision.STOP:
                        return TurnResult(
                            turn=turn,
                            reason=TurnEndReason.BLOCKED,
                            steps=step,
                            text="".join(parts),
                            usage=usage,
                            error={"code": str(ErrorCode.TURN_STOPPED), "message": stop.reason},
                        )
                    if stop.decision is TurnStopDecision.NUDGE:
                        # 不结束：提醒进下一步的 system，回到 while 顶部。
                        # 这不是无界循环——每回头一次都要吃一个 step，而 step 由
                        # `max_steps` 封顶，撞上之后走下面那条 BLOCKED。
                        self._turn_stop_notes = stop.notes
                        continue
                    return TurnResult(
                        turn=turn,
                        reason=TurnEndReason.COMPLETED,
                        steps=step,
                        text="".join(parts),
                        usage=usage,
                    )

                # 走到这里说明本步有工具调用。此时工具**必须**执行：跳过它们会在日志里
                # 留下没有结果的 `assistant.tool_calls`，下一次请求会被网关判成协议错误。
                # 所以 STOP 在这里的意思是"跑完这一批就收工"（想拦单个调用请用
                # `tools/pre-execute`），NUDGE 的提醒则顺延到下一步。
                if stop.decision is TurnStopDecision.NUDGE:
                    self._turn_stop_notes = stop.notes

                await self._run_tools(calls, turn, step)

                # 工具结果压力：本步执行完、历史已追加后再判定。压掉的是**更早**的
                # 一段（from-tail 保留），刚产出的结果仍在近期保留区，不影响本步产出。
                # 压缩失败会自行放弃并留冷却；这里的返回值不驱动控制流，只是让类型
                # 检查明确"调用被 await 过"。
                await self._compact_if_tool_pressure(spec, turn)

                if stop.decision is TurnStopDecision.STOP:
                    return TurnResult(
                        turn=turn,
                        reason=TurnEndReason.BLOCKED,
                        steps=step,
                        text="".join(parts),
                        usage=usage,
                        error={"code": str(ErrorCode.TURN_STOPPED), "message": stop.reason},
                    )

            # 步数用尽：不是错误，是"被预算挡住"。
            return TurnResult(
                turn=turn,
                reason=TurnEndReason.BLOCKED,
                steps=self._steps,
                text="".join(parts),
                usage=usage,
                error={
                    "code": str(ErrorCode.UNKNOWN),
                    "message": f"step budget exhausted ({self._config.max_steps})",
                },
                interrupted=interrupted,
            )
        except Cancelled as exc:
            self._cancel = exc.token
            return TurnResult(
                turn=turn,
                reason=TurnEndReason.ABORTED,
                steps=self._steps,
                text="".join(parts),
                usage=usage,
                cancel_cause=str(exc.cause),
                interrupted=True,
            )
        except Exception as exc:  # 兜底：任何未预期异常都必须让 turn 正常收尾
            agent_error = as_agent_error(exc)
            return TurnResult(
                turn=turn,
                reason=TurnEndReason.ERROR,
                steps=self._steps,
                text="".join(parts),
                usage=usage,
                error=agent_error.to_json(),
            )

    # —— 工具 ——

    def _declared_danger(self, name: str) -> str | None:
        """工具定义声明的档位（read/write/exec/destructive）；未知定义返回 None。"""
        try:
            definition = self._executor.registry.get(name)
        except AttributeError:  # 测试桩可能没有完整执行器
            return None
        if definition is None:
            return None
        danger = getattr(definition, "danger", None)
        return str(getattr(danger, "value", danger)) if danger is not None else None

    def _declared_target_args(self, name: str) -> tuple[str, ...]:
        """工具定义声明为资源目标的参数键；未知定义/测试桩返回空（保守无写证据）。"""
        try:
            definition = self._executor.registry.get(name)
        except AttributeError:  # 测试桩可能没有完整执行器
            return ()
        if definition is None:
            return ()
        target_args = getattr(definition, "target_args", ())
        return tuple(target_args) if target_args else ()

    async def _run_tools(self, calls: Sequence[ToolCallBlock], turn: int, step: int) -> None:
        for call in calls:
            self._log.tool_call(
                call.id,
                call.name,
                call.arguments,
                turn=turn,
                step=step,
                # FIX-02：把工具定义声明的档位一并落盘，证据投影据此区分读写，
                # 不再靠工具名字符串猜测副作用（未知定义 → None → 保守处理）。
                danger=self._declared_danger(call.name),
                # CLOSE-01：同时落盘声明的资源目标参数键，写证据据此严格绑定目标。
                target_args=self._declared_target_args(call.name),
            )
            self._log.tool_start(call.id, turn=turn, step=step)
            await self._bus.emit(
                EVENT_TOOL_START,
                ToolStarted(
                    turn=turn,
                    step=step,
                    tool_call_id=call.id,
                    name=call.name,
                    arguments=call.arguments,
                ),
            )
        # 先落盘再执行：崩溃后靠这几条事件判断"跑没跑过"。
        await self._log.flush(durable=True)

        ctx = ToolContext(
            session_id=self.session_id,
            turn=turn,
            step=step,
            cancel=self._cancel,
            services=self._services,
        )
        allowed_names = set(self._tool_specs_by_names())
        # 来源收窄（技能/扩展撤权）后移除的工具不再执行：即使模型仍发出同名调用，
        # 也直接以 TOOL_DENIED 记为未执行，不进入执行器。未知工具仍交给执行器按
        # 原有 TOOL_NOT_FOUND 处理；未被来源过滤的调用继续走原 Policy 权限链。
        runnable = [
            call
            for call in calls
            if call.name in allowed_names or self._executor.registry.get(call.name) is None
        ]
        run_by_id: dict[str, ToolRun] = {}
        if runnable:
            for completed in await self._executor.run_batch(runnable, ctx):
                run_by_id[completed.tool_call_id] = completed
        runs: list[ToolRun] = []
        for call in calls:
            resolved = run_by_id.get(call.id)
            if resolved is None:
                resolved = ToolRun(
                    tool_call_id=call.id,
                    name=call.name,
                    outcome=ToolOutcome(
                        content=(
                            f"{ErrorCode.TOOL_DENIED}: 工具 {call.name} 当前未授权或已被移除，未执行。"
                        ),
                        is_error=True,
                        code=str(ErrorCode.TOOL_DENIED),
                    ),
                    decision=Decision(
                        kind=DecisionKind.DENY,
                        reason="tool removed by active context sources",
                        rule="context-source-filter",
                    ),
                    duration_ms=0,
                    execution=ToolExecution.NOT_EXECUTED,
                )
            runs.append(resolved)
        for run, call in zip(runs, calls, strict=True):
            # `run.arguments` 只有被 `tools/pre-execute` 改写过时才有值。不记的话，
            # "沙箱到底把它改成了什么"在日志里永远没有答案，而重放时会用原始参数
            # 复现出另一个结局。
            effective = run.arguments if run.arguments is not None else call.arguments
            message = ToolResultMessage(
                tool_call_id=call.id,
                content=[
                    TextBlock(text=run.outcome.content),
                    *_image_blocks(run.outcome),
                    *run.outcome.widgets,
                ],
                is_error=run.outcome.is_error,
            )
            result_event = self._log.tool_result(
                message,
                code=run.outcome.code,
                duration_ms=run.duration_ms,
                value=run.outcome.value,
                action=(
                    run.outcome.action.model_dump(mode="json", exclude_none=True)
                    if run.outcome.action is not None
                    else None
                ),
                arguments=run.arguments,
                execution=run.execution,
            )
            self._persist_state_change(run, turn=turn, step=step)
            if self._config.context_2_0:
                try:
                    self._task_memory.register_tool_result(
                        tool=run.name,
                        tool_call_id=call.id,
                        seq=result_event.seq,
                        is_error=run.outcome.is_error,
                        code=run.outcome.code,
                        content=run.outcome.content,
                        arguments=effective,
                        turn=turn,
                        step=step,
                    )
                except Exception:
                    _LOGGER.warning(
                        "task memory tool registration failed (session=%s tool=%s)",
                        self.session_id,
                        run.name,
                        exc_info=True,
                    )
            # 漂移检测吃的是"模型看到的东西"：工具名 + 参数 + 是否报错 + 报错正文。
            # 用**实际执行**的参数：钩子把两次不同的调用改写成同一个，那不是"换了
            # 一次新尝试"；反过来同一个调用被改写成了不同的两个，那才是。
            self._drift.record_call(
                run.name,
                effective,
                is_error=run.outcome.is_error,
                code=run.outcome.code,
                content=run.outcome.content,
            )
            await self._bus.emit(
                EVENT_TOOL_FINISH,
                ToolFinished(
                    turn=turn,
                    step=step,
                    tool_call_id=run.tool_call_id,
                    name=run.name,
                    outcome=run.outcome,
                    decision=run.decision,
                    duration_ms=run.duration_ms,
                ),
            )
        self._log.step_end(turn, step, finish="tool_calls")
        # 计划快照在整批跑完之后取一次：同一批里假如先 todo_write 又改回来，
        # 逐条取会把中间态当成"推进过"，停滞计时被无意义地重置。
        self._drift.record_plan(self._todos_snapshot(), step=step)
        await self._raise_drift(turn=turn, step=step)

    # —— 组装 ——

    async def _raise_drift(self, *, turn: int, step: int) -> None:
        """算一次漂移，落进下一步的 prompt，同时广播给 UI。

        两处都要给：模型需要被纠正，用户需要知道"它刚才在打转、我已经干预"。
        只做前者的话，界面看起来一切正常，而实际上这一轮刚被救回来一次。
        """
        drifts = self._drift.detect(step)
        self._drift_note = "\n".join(item.text for item in drifts) or None
        for item in drifts:
            await self._bus.emit(
                EVENT_DRIFT,
                DriftNoticed(turn=turn, step=step, code=item.code, text=item.text),
            )

    def _plan_note(self) -> str | None:
        """当前计划的渲染，进 system。

        从日志投影读，理由与 `_todos_snapshot` 相同：同一批里可能写了两次，
        只有最后落盘的那份是事实。

        写进 system 而不是继续依赖工具结果，是因为工具结果是普通消息——压缩与裁剪
        都会遮蔽它。计划一旦从 surface 消失，模型就真的不知道自己做到第几步了，
        而界面仍然显示正常（它读投影），于是这件事对用户完全不可见。

        **但 system 是不可裁剪的容器**，所以这里必须自己有界：否则修好"计划会消失"
        只会换来"计划会膨胀"，而膨胀没有任何回收路径。取舍顺序是
        进行中 → 未开始 → 已完成（从最近往前）——前两类是"还要做什么"，
        已完成的只是背景。放不下的部分明说条数：静默截断会让
        "计划有 200 项"和"计划有 30 项"变成同一件事。
        """
        items = [item for item in latest_todos(self._log.events) if isinstance(item, dict)]
        rows: list[tuple[str, str]] = []
        for item in items:
            content = str(item.get("content", "")).strip()
            if not content:
                continue
            status = str(item.get("status", TodoStatus.PENDING.value))
            mark = {
                TodoStatus.COMPLETED.value: "x",
                TodoStatus.IN_PROGRESS.value: ">",
            }.get(status, " ")
            rows.append((mark, content))
        if not rows:
            return None

        # 排序只决定"谁先占额度"，输出仍按原顺序（`sorted(chosen)`）——
        # 计划的可读性来自它与 `todo_write` 里写的顺序一致。
        order = (
            [index for index, (mark, _) in enumerate(rows) if mark == ">"]
            + [index for index, (mark, _) in enumerate(rows) if mark == " "]
            # 已完成的从尾部往前：最近完成的项最可能与当前工作相关。
            + [index for index, (mark, _) in enumerate(rows) if mark == "x"][::-1]
        )

        chosen: set[int] = set()
        used = 0
        for index in order:
            line = f"- [{rows[index][0]}] {rows[index][1]}"
            if len(chosen) >= PLAN_NOTE_MAX_ITEMS or used + len(line) + 1 > PLAN_NOTE_MAX_CHARS:
                continue
            chosen.add(index)
            used += len(line) + 1

        lines = [f"- [{rows[index][0]}] {rows[index][1]}" for index in sorted(chosen)]
        if not lines:
            return None

        done = sum(1 for mark, _ in rows if mark == "x")
        shown_done = sum(1 for index in chosen if rows[index][0] == "x")
        dropped_active = sum(
            1 for index, (mark, _) in enumerate(rows) if mark != "x" and index not in chosen
        )
        footer: list[str] = []
        if dropped_active:
            footer.append(f"（另有 {dropped_active} 项未完成未展开）")
        if done > shown_done:
            footer.append(f"（另有 {done - shown_done} 项已完成未展开）")
        header = f"（{done}/{len(rows)} 已完成；[>] 是当前正在做的那一项）"
        return "\n".join([header, *lines, *footer])

    def _todos_snapshot(self) -> list[tuple[str, str]]:
        """当前计划的 (内容, 状态) 快照，喂给漂移检测。

        从日志投影读，不从工具返回值读：同一批里可能有两次 todo_write，
        只有最后落盘的那一份是事实。
        """
        return [
            (str(item.get("content", "")), str(item.get("status", "")))
            for item in latest_todos(self._log.events)
            if isinstance(item, dict)
        ]

    def _persist_state_change(self, run: ToolRun, *, turn: int, step: int) -> None:
        """有些工具的产出是**状态**而不是数据，必须单独落一条事件。

        todo 清单就是这种：刷新页面、重启进程、导出对话，看到的都必须是同一份计划，
        所以它不能只活在某一轮的内存里，也不能只藏在 `tool/result.value` 里——
        后者要求每个读日志的人都先知道"去解析 todo_write 的输出"。独立事件把这份
        知识收进 `SessionEventType` 一处。

        放在 loop 而不是工具内部：工具不允许 import session（分层约束），
        而且"什么时候成为事实"本来就该由 loop 决定。
        特判工具名而不是做一个通用副作用协议：现在只有一个，等第二个出现再抽——
        提前抽出来的协议，形状一定是错的。
        """
        if run.name != "todo_write" or run.outcome.is_error:
            return
        raw = run.outcome.value
        if not isinstance(raw, dict):
            return
        todos = raw.get("todos")
        if not isinstance(todos, list):
            return
        items = [TodoItem.model_validate(item) for item in todos]
        self._log.todo_update(items, turn=turn, step=step)

    def _messages(self, spec: CallSpec) -> list[Message]:
        """这一步实际发给模型的消息。

        三步，顺序不能变：

        1. 先让 system 入院（文本变了才写一条 `system/message`）；
        2. 从日志折出节点——system 就在里面，不另传；
        3. 超预算时把"丢掉哪一段"写成 `context/trimmed`，然后重新折一次。

        第 3 步为什么"写完再折"而不是"就地少几条消息"：裁剪必须是一条 surface
        事件才能在重放时复现。就地少几条，日志里就没有任何东西能解释模型为什么
        没看到更早的内容——那正是这次审计抓出来的 P0。
        """
        self._admit_system(spec)
        # 摘要按**事件**取出并单独交给装配器，而不是留在节点列表里排队首：
        # 留在队首意味着裁剪第一刀就砍它，而那一刀会把它永久遮蔽掉（见 `BuiltContext`）。
        summary_seq = self._visible_summary_seq()
        summary = self._summary_for_prompt()
        nodes = self._surface_nodes(summary_seq)
        built = self._context.build(nodes, summary=summary)
        if built.trimmed:
            start_seq, end_seq = self._trimmed_range(built.dropped_seqs)
            self._log.context_trimmed(
                start_seq=start_seq,
                end_seq=end_seq,
                before_chars=built.dropped_chars,
                units=built.dropped_units,
            )
            self._log_context_diagnostic(
                reason="trimmed",
                counts={
                    "dropped_units": built.dropped_units,
                    "dropped_chars": built.dropped_chars,
                },
                notes=[f"start_seq={start_seq} end_seq={end_seq}"],
            )
            built = self._context.build(self._surface_nodes(summary_seq), summary=summary)
        if built.truncated:
            # 硬上限触发：超大消息被头尾截断（完整原文可按 seq 回查）。
            self._log_context_diagnostic(
                reason="truncated",
                counts={
                    "truncated_chars": built.truncated_chars,
                    "truncated_units": len(built.truncated_seqs),
                },
                notes=[f"seq={','.join(str(seq) for seq in built.truncated_seqs[:8])}"],
            )
        self._log_context_diagnostic(
            reason="assembled",
            counts={
                "messages": len(built.messages),
                "system_chars": built.system_chars,
                "summary_chars": built.summary_chars,
                "task_chars": built.task_chars,
                "history_chars": built.history_chars,
            },
            budget={"max_chars": self._config.max_chars},
        )
        self._report_context_usage(built)
        self._warn_if_system_too_large(built)
        messages = list(built.messages)
        # 段级增量：把从 system 移出的瞬时节作为 user 快照注入。位置在 system（以及
        # 可能的摘要）之后、历史之前——它是"这一步的当下指令"，不该混进可裁剪的历史，
        # 也不能让 system 前缀因它而每步变化。不进 surface、不写日志：它可由本步状态
        # 重算，重放时一致。system 仍是单例，折叠/压缩/预算体系完全不动。
        snapshot = self._last_prompt.runtime_snapshot if self._last_prompt is not None else ""
        if snapshot:
            insert_at = 1 if messages and messages[0].role == "system" else 0
            messages.insert(
                insert_at,
                UserMessage(content=[TextBlock(text=f"[运行时快照·仅本步有效]\n{snapshot}")]),
            )
        return messages

    def _trimmed_range(self, dropped_seqs: Sequence[int]) -> tuple[int, int]:
        """把一批被丢弃的节点折成一个合法的 `surface.replace` 区间。

        不能直接取 `dropped_seqs[0]` / `[-1]`：`context/trimmed` 与 `compaction`
        两类代替者节点的**身份 seq 是日志末尾的写入位置**，而它出现的位置是被它
        替代区间的起点。于是一轮里第二次裁剪时，被丢弃的节点列表会同时包含上一轮
        裁剪注记的 seq（大）和它后面的普通消息 seq（小），首尾一取就是
        `start > end` 的非法区间——`fold_surface_nodes` 直接报 SESSION_CORRUPT，
        整轮 turn 失败。这不是理论问题：预算较小、工具结果较长时第二次裁剪必现。

        所以端点按"真实被遮蔽的原始范围"来算：普通节点用自己的 seq，代替者节点用
        它自己 surface 的区间。代替者自身的身份 seq 不参与——它本来就不会在自己的
        seq 处输出（有 surface 的事件会被跳过），把大 seq 纳入端点是唯一会连带遮掉
        保留节点的写法。
        """
        events = {event.seq: event for event in self._log.events}
        starts: list[int] = []
        ends: list[int] = []
        for seq in dropped_seqs:
            event = events.get(seq)
            surface = event.surface if event is not None else None
            if isinstance(surface, SurfaceReplace):
                starts.append(surface.start_seq)
                ends.append(surface.end_seq)
            else:
                starts.append(seq)
                ends.append(seq)
        return min(starts), max(ends)

    def _summary_for_prompt(self) -> Message | None:
        """注入用的摘要：注入侧有**真实**长度上限，且不许动【未完成】【关键决定】。

        生成侧由 `compact.summary_chars` 管，注入侧以前什么也不管——两处都不裁剪，
        所以一条过大的摘要（外部手改、旧版本生成）可以永久占着预算。这里给它一个
        上限：按信息价值先丢【进展】，两段关键内容逐字保留，实在超也让它超。

        改写是纯函数（同一份摘要 + 同一个上限 → 同一段文本），所以"请求可从日志
        复现"仍然成立：日志里留的是原件，这里只是注入时的视图。
        """
        message = self._visible_summary_message()
        if message is None:
            return None
        limit = summary_inject_limit(self._config.max_chars)
        text, compressed = compress_summary(message.text, limit)
        if not compressed:
            return message
        return message.model_copy(update={"content": [TextBlock(text=text)]})

    def _surface_nodes(self, summary_seq: int | None) -> list[tuple[int, Message]]:
        """折出节点，并把摘要节点滤掉——它由 `_visible_summary_message` 单独注入。

        不滤就会注入两遍：一份来自 surface，一份来自事件。滤掉之后即便裁剪已经把
        这个 seq 遮蔽了，过滤也只是空操作，摘要仍然在。

        Context 2.0：其他任务的压缩摘要节点也一并滤掉（任务切换后旧摘要不得回流）。

        工具结果在模型可见文本前标注 `[seq=N]`：经验写入等工具要求模型引用真实
        事件序号，而事件正文里本来没有这个编号。模型此前只能猜，于是把 turn/start
        当成工具结果引用。标注只是定位前缀，不是证据正文——`observed` 仍要从原文
        逐字摘录，不能把 `[seq=N]` 一起抄进去。
        """
        hidden_summary_seqs = (
            {
                event.seq
                for event in self._log.events
                if event.type is SessionEventType.COMPACTION
                and not self._compaction_is_current_task(event)
            }
            if self._config.context_2_0
            else set()
        )
        return [
            _annotate_tool_result_seq(node)
            for node in fold_surface_nodes(self._log.events)
            if (summary_seq is None or node[0] != summary_seq)
            and node[0] not in hidden_summary_seqs
        ]

    def _report_context_usage(self, built: BuiltContext) -> None:
        """把五部分的实际占用记一笔。数字来自装配结果，不是配置里的上限。

        记录本身是"能查看每部分占多少"的落点，但它的**去重**更重要：`_messages`
        每一步都会跑，不去重就是每步一条完全相同的日志，而那种日志等于没有。

        五部分与容器的关系不是一对一——"当前任务"横跨两处（system 里的目标与计划、
        消息列表里的任务原文），"近期对话"必须从消息列表里扣掉任务那一段才算得对。
        所以这里的账是"按逻辑部分汇总"，不是"数一数有几个容器"。
        """
        prompt = self._last_prompt
        usage = {
            "rules": prompt.group_chars("rules") if prompt is not None else built.system_chars,
            "task": (prompt.group_chars("task") if prompt is not None else 0) + built.task_chars,
            "memory": prompt.group_chars("memory") if prompt is not None else 0,
            "recent": built.history_chars,
            "summary": built.summary_chars,
        }
        degraded = prompt.degraded if prompt is not None else ()
        decision = self._last_guard_decision
        token_key: tuple[object, ...] | None = (
            (
                self._last_estimated_input,
                self._last_guard_window,
                decision.enabled,
                decision.input_budget,
                decision.output_reserve,
                decision.safety_margin,
            )
            if decision is not None
            else None
        )
        key: tuple[object, ...] = (
            tuple(sorted(usage.items())),
            degraded,
            built.system_chars,
            token_key,
        )
        # 预算状态与"记账有没有变"分开判：额度会在 `reconfigure` 时变，而 usage 指纹
        # 里不含额度——只靠下面那个 key，换配置导致的冲突就永远不会被报出来。
        self._report_budget_state(prompt)
        if key == self._usage_key:
            return
        self._usage_key = key

        total = sum(usage.values())
        detail = (
            " ".join(f"{part.key}={part.chars}" for part in prompt.parts)
            if prompt is not None
            else ""
        )
        # token 口径与字符口径并列记录（M16）：字符账回答"平时留多少历史"，
        # token 账回答"这一次装不装得下"，两套账不能互相替代。
        _LOGGER.debug(
            "context usage: rules=%d task=%d memory=%d recent=%d summary=%d "
            "total=%d/%d system=%d/%d over=%d | "
            "tokens=%s/%s window=%s reserve=%s margin=%s guard=%s | %s",
            usage["rules"],
            usage["task"],
            usage["memory"],
            usage["recent"],
            usage["summary"],
            total,
            self._config.max_chars,
            built.system_chars,
            prompt.budget if prompt is not None else 0,
            prompt.overflow_chars if prompt is not None else 0,
            self._last_estimated_input,
            decision.input_budget if decision is not None and decision.enabled else None,
            self._last_guard_window,
            decision.output_reserve if decision is not None and decision.enabled else None,
            decision.safety_margin if decision is not None and decision.enabled else None,
            bool(decision is not None and decision.enabled),
            detail,
        )

    def _report_budget_state(self, prompt: BuiltPrompt | None) -> None:
        """降级之后到底有没有把 system 放进额度里——四种状态，只有变化时才记一条。

        为什么要单独一个方法：`degraded` 与 `over_budget` 是两件事，而以前的告警只
        认前者。后果是"删光了普通说明仍然放不下"被报成"已适配预算"——日志上一句
        `degraded to fit budget`，实际请求却超了三百字。这类谎最难查，因为它看起来
        像已经处理过了。

        四态与对应口径：

        - 没降级、没超 → 不报（正常）。
        - 降级了、没超 → `degraded to fit budget`（成功，保留原前缀）。
        - 降级了、还超   → `budget conflict: still over budget after degrading ...`。
        - 没降级、超了   → `budget conflict: over budget with nothing degradable ...`。
          这一态是 `hard >= target`：能砍的都砍光了，剩下的全是规则与约束。

        指纹只含 `(over_budget, degraded)`，**不含溢出字数**：溢出随内容逐字变化，
        放进去等于每一步都算"状态变了"，而这条告警是给人看的，不是表格。具体数值
        在 `context usage:` 那行的 `over=` 里，那份是 DEBUG、且按内容去重。
        """
        if prompt is None:
            return
        state = (prompt.over_budget, prompt.degraded)
        if state == self._budget_state:
            return
        self._budget_state = state
        budget = prompt.budget
        chars = prompt.chars
        overflow = prompt.overflow_chars
        if prompt.over_budget and prompt.degraded:
            _LOGGER.warning(
                "system prompt budget conflict: still over budget after degrading %s "
                "(actual=%d, budget=%d, overflow=%d, session=%s). Degradation stopped "
                "because the rest is protected: rules, constraints and open plan items "
                "are never removed to make room.",
                ", ".join(prompt.degraded),
                chars,
                budget,
                overflow,
                self.session_id,
            )
        elif prompt.over_budget:
            _LOGGER.warning(
                "system prompt budget conflict: over budget with nothing degradable "
                "(actual=%d, budget=%d, overflow=%d, session=%s). Every section is "
                "protected, so the excess comes out of the message history.",
                chars,
                budget,
                overflow,
                self.session_id,
            )
        elif prompt.degraded:
            _LOGGER.warning(
                "system prompt degraded to fit budget: %s (system=%d, budget=%d, "
                "session=%s). Truncated sections say so in place; source files are "
                "untouched.",
                ", ".join(prompt.degraded),
                chars,
                budget,
                self.session_id,
            )

    def _warn_if_system_too_large(self, built: BuiltContext) -> None:
        """降级之后仍然过大时告警。**只报不做**。

        这条告警的位置变了：以前它是唯一的反应，现在是**最后一道**。system 会先按
        优先级让位（技能 → 事实 → 产品定位 → 项目约定的普通说明 → 计划的已完成项），
        让位完还超，才说明剩下的全是不能动的（身份、规则、关键约束、进行中的计划），
        那种超限任何自动手段都救不了——再砍就是砍规则，而砍完模型会开始编造路径和流程，
        还不报错。"响亮的超预算"永远好过"静默的没规则"。
        """
        if not self._config.max_chars:
            return
        prompt = self._last_prompt
        # 超出**自己的额度**由 `_report_budget_state` 单独报（那是冲突，不是"占比偏高"）。
        # 这里只管另一种：没超额度、但已经吃掉总预算的一半以上。两者都报会让同一件事
        # 出现两条告警，而告警越多越没人看。
        if prompt is not None and prompt.over_budget:
            return
        if prompt is not None and prompt.degraded:
            return  # 已经尽力降级，降级不解决问题时才轮到这条告警
        limit = int(self._config.max_chars * SYSTEM_WARN_RATIO)
        if built.system_chars <= limit or built.system_chars <= self._system_warned_chars:
            return
        self._system_warned_chars = built.system_chars
        _LOGGER.warning(
            "system prompt is %d chars, %.0f%% of max_chars=%d (warn at %.0f%%); "
            "session=%s. This part is never trimmed or compacted, so the excess "
            "comes out of the message history.",
            built.system_chars,
            built.system_chars / self._config.max_chars * 100,
            self._config.max_chars,
            SYSTEM_WARN_RATIO * 100,
            self.session_id,
        )

    def _system_prompt(self, spec: CallSpec) -> BuiltPrompt:
        """组装 system，并把这一轮的明细留在 `_last_prompt` 上供记账使用。

        额度在这里算而不是存进 builder：`self._prompt` 只在 `__init__` 里造一次，
        而 `max_chars` 会随 `reconfigure` 变——存进去就会在换配置之后变成旧值，
        而且不会有任何地方报错（与 `_context` / `_compactor` 必须一起换是同一个理由）。
        """
        # 来源身份在这里补进 block：`SourceBlock` 是来源自己造的，它不知道"调用我的
        # 那个来源叫什么名字"；而预算降级必须认得出哪一段是技能、哪一段是记忆。
        # 一处统一填，比让每个来源自己记得填更可靠。
        blocks: list[SourceBlock] = []
        failures: list[str] = []
        for source in self._sources:
            try:
                block = source.contribute()
            except Exception as exc:
                # 扩展来源（技能/记忆/经验）失败不能拖垮整个 turn；明确记录不可用，
                # 不用另一套数据静默顶替（权威记忆后端失效不双写/不切库）。
                label = str(getattr(source, "name", type(source).__name__))
                failures.append(label)
                _LOGGER.warning(
                    "context source failed (session=%s source=%s): %s",
                    self.session_id,
                    label,
                    type(exc).__name__,
                    exc_info=True,
                )
                continue
            if block is not None:
                blocks.append(replace(block, name=source.name))
        self._source_failures = failures
        catalog = self._tool_catalog_source()
        if catalog is not None:
            blocks.append(catalog)
        if failures:
            blocks.append(
                SourceBlock(
                    title="上下文来源不可用",
                    body=(
                        "以下上下文来源本轮读取失败、未注入："
                        + "、".join(failures)
                        + "。内置能力仍可用；不会用另一套数据静默替代不可用的权威来源。"
                    ),
                )
            )
            self._log_context_diagnostic(
                reason="source_failed",
                counts={"failed_sources": len(failures), "sources": len(self._sources)},
                notes=[f"failed={','.join(failures)}"],
            )
        # 任务状态块按需渲染（信息不变时复用缓存）。开关关闭时返回 (None, None)，
        # prompt 的形状与引入前逐字一致。
        task_state_note, task_dynamic_note = self._render_task_state_notes()
        # R08：把"可提出变更"的规则提示并入已有任务状态块，不新增请求、不替模型决策。
        if self._brief_change_hint:
            task_state_note = (
                task_state_note + "\n" + self._brief_change_hint
                if task_state_note
                else self._brief_change_hint
            )
        prompt = self._prompt.build(
            PromptContext(
                cwd=str(self._log.meta.cwd or ""),
                model=spec.model,
                provider=spec.provider,
                # 只到日期。带 %H:%M 会让 system 每分钟变一次，而 system 在最前面，
                # 一变就把整条前缀缓存作废——这正是 prompt.py 自己文档里要求避免的事。
                # 一天一变是可接受的代价；"现在几点"属于 per-step 上下文，见 ENGINE_GAP §5。
                now=self._clock.now().strftime("%Y-%m-%d"),
                platform=f"{platform_module.system()} {platform_module.release()}",
                # 与工具描述共用同一个探测入口：模型在 system 里看到的 shell
                # 必须与 shell 工具真正使用的解释器一致，否则又回到"换了 shell
                # 没换语法"的老坑（审计 §12 R2）。
                shell_info=detect_shell_environment().describe(),
                sources=tuple(blocks),
                extra_rules=self._extra_rules,
                goal_note=self._goal_note(),
                drift_note=self._drift_note,
                plan_note=self._plan_note(),
                step_notes=self._step_notes,
                task_state_note=task_state_note,
                task_dynamic_note=task_dynamic_note,
            ),
            system_budget=system_budget_for(self._config.max_chars),
            split_dynamic=self._config.split_dynamic_sections,
        )
        self._last_prompt = prompt
        return prompt

    def _system_text(self, spec: CallSpec) -> str:
        """最终生效的 system 正文。

        保留字符串接口而不是让调用方都改用 `_system_prompt()`：降级只改变**内容**，
        不改变"system 就是一串文本"这件事，而且历史调用方（测试直接取文本做断言）
        不需要知道预算机制的存在。
        """
        return self._system_prompt(spec).text

    def _admit_system(self, spec: CallSpec) -> None:
        """文本变了才写一条 `system/message`。

        "变了吗"这个判断是整件事的关键：每步无条件重写会让日志里堆满一模一样的
        system 事件；而**永不写**会让模型看到的规则在日志里根本没有出处（这正是
        修之前的状况——`system_message()` 有定义，零调用）。

        入院的 system 每次覆盖上一条（`fold_surface_nodes` 里 system 是单例），
        所以日志里能留下"规则什么时候改过"，而请求里永远只有一份。
        """
        text = self._system_text(spec)
        if text == self._admitted_system:
            return
        self._log.system_message(text)
        self._admitted_system = text

    def _goal_note(self) -> str | None:
        """只报"有个目标、它什么状态"，**不报原文**。

        报原文的版本试过一次就知道问题在哪：用户换话题之后，那句旧目标每轮都
        重新出现一次，模型于是继续按旧目标回答，而它甚至不知道这是残留。
        内容让模型自己 `get_goal` 读——需要时读一次，不需要时看不见。
        """
        goal = self._goal.get()
        if goal is None or goal.finished:
            return None
        return (
            f"有一个未完成的目标（{goal.phase}，修订 {goal.revision}，"
            f"goal_id {goal.id}）。内容用 get_goal 读。"
            "用户换了话题、或目标已作废时，用 update_goal 的 clear 结束它。"
        )

    def _trace_notify(self, summary: dict[str, Any]) -> None:
        """把请求摘要推给本轮已有的 SSE 总线，不新建实时通道。"""
        try:
            asyncio.get_running_loop().create_task(self._bus.emit(EVENT_LLM_TRACE, summary))
        except Exception:
            pass

    async def _on_retry(self, record: RetryRecord, turn: int, step: int) -> None:
        self._log.llm_retry(
            record.attempt, record.delay, record.code, record.message, turn=turn, step=step
        )
        await self._bus.emit("agent/retry", record)

    def _persist_partial(
        self,
        chunks: Sequence[StreamChunk],
        turn: int,
        step: int,
        spec: CallSpec,
        reason: FinishReason,
    ) -> None:
        """中断/出错的流也要落盘半截内容，否则模型下一轮重复输出同一段。"""
        if not chunks:
            return
        folded = fold_chunks([*chunks, FinishChunk(reason=reason)])
        if not folded.message.content:
            return
        self._log.assistant_message(
            folded.message, usage=folded.usage, model=spec.model, provider=spec.provider
        )


def new_call_id() -> str:
    return f"call_{secrets.token_hex(6)}"


def _image_blocks(outcome: ToolOutcome) -> list[ImageBlock]:
    """把工具交上来的附图变成消息里的图片块。

    这里只做"路径 → file:// URL"，**不做编码**：编码放在发请求那一刻
    （`openai_compat._image_url`）。理由是历史与日志要能存得住——
    base64 进 JSONL 会让一行变成几 MB，而模型重放历史时又要再读一遍。

    绝对路径统一转成 file://：`ImageBlock` 只有一个 `url` 字段，
    留一个裸路径在 Windows 上会被当成相对 URL 拼到 base_url 后面。
    """
    blocks: list[ImageBlock] = []
    for image in outcome.images:
        url = (
            image.path if image.path.startswith("file://") else Path(image.path).absolute().as_uri()
        )
        blocks.append(ImageBlock(media_type=image.media_type, url=url))
    return blocks


def _step_blocked(step: int, exc: BaseException) -> dict[str, JsonValue]:
    """把"谁拒绝了这一步"压成 `turn/end.error`。

    保留 `AgentError` 的错误码：拒绝常常是有语义的（策略拒绝、配额用尽），
    统一成 UNKNOWN 会让人分不清"钩子说不行"和"钩子写崩了"。
    """
    code = str(exc.code) if isinstance(exc, AgentError) else str(ErrorCode.UNKNOWN)
    return {
        "code": code,
        "message": f"step {step} blocked by {EVENT_AGENT_PRE_STEP}: {type(exc).__name__}: {exc}",
    }


_END_TASK_RE = re.compile(
    r"(结束|取消|终止|放弃|关闭)(当前|这个|该)?任务"
    r"|任务(就)?(到此结束|结束|取消|终止)"
    r"|到此为止"
)


def _is_user_end_signal(text: str) -> bool:
    """用户是否明确表示结束当前（轻量）任务。

    只在短句里识别：长段需求里提到“结束任务”通常是在描述需求，不是结束指令。
    """
    stripped = (text or "").strip()
    if not stripped or len(stripped) > 80:
        return False
    return bool(_END_TASK_RE.search(stripped))


def _failure_detail(exc: BaseException | None) -> str:
    """把 AgentError 的错误码与详情压成一行，供日志归因。

    只打 `exc_info` 不够：`LlmError` 的 400 详情在 `details["body"]` 里，
    而 traceback 只会告诉你"抛了 LlmError"，不会告诉你网关说了什么。
    """
    if isinstance(exc, AgentError):
        detail = f"{exc.code}: {exc.message}"
        body = exc.details.get("body")
        if isinstance(body, str) and body:
            return f"{detail} | {body[:300]}"
        return detail
    return f"{type(exc).__name__}: {exc}" if exc is not None else "unknown"


__all__ = ["Agent", "AgentConfig", "TurnResult", "new_call_id"]
