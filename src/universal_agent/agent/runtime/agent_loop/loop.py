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

import functools
import logging
import platform as platform_module
import secrets
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from pydantic import Field

from universal_agent.agent.context.builder.builder import ContextBuilder
from universal_agent.agent.context.builder.compact import Compactor
from universal_agent.agent.context.session.events import TurnEndReason
from universal_agent.agent.context.session.goal import SessionGoalService
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.projection import latest_todos
from universal_agent.agent.context.session.surface import fold_surface_nodes
from universal_agent.agent.intelligence.contracts.fold import fold_chunks
from universal_agent.agent.intelligence.contracts.meter import TokenMeter
from universal_agent.agent.intelligence.contracts.types import (
    FinishChunk,
    FinishReason,
    ImageBlock,
    JsonValue,
    Message,
    StreamChunk,
    StrictModel,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    ToolSchema,
    Usage,
)
from universal_agent.agent.intelligence.prompting.prompt import (
    ContextSource,
    PromptBuilder,
    PromptContext,
)
from universal_agent.agent.intelligence.routing.registry import (
    CallSpec,
    LlmRegistry,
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
from universal_agent.agent.kernel.types.todo import TodoItem
from universal_agent.agent.runtime.agent.inbox import InboxItem, InboxKind, SteeringInbox
from universal_agent.agent.runtime.agent_loop.drift import DriftDetector
from universal_agent.agent.runtime.state.events import (
    EVENT_AGENT_PRE_STEP,
    EVENT_AGENT_TURN_STOPPING,
    EVENT_ASSISTANT,
    EVENT_CHUNK,
    EVENT_COMPACTED,
    EVENT_DRIFT,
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
from universal_agent.extensions.capabilities.contracts.types import ToolContext, ToolOutcome
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor, ToolRun

_LOGGER = logging.getLogger(__name__)

# 压不动之后停几轮再试。3 轮足够让新消息把收益重新变得可观，又不至于让上下文失控。
_COMPACT_COOLDOWN_TURNS = 3
# 摘要必须比原文小到这个比例以下才算"压动了"。0.6 是经验值：
# 收益低于 40% 时，省下的 token 抵不上"细节被改写"的风险，还多花一次调用。
_COMPACT_MIN_GAIN = 0.6
# 发前检查的阈值：估算值超过窗口的这个比例就先压。留 10% 不是保险，是**必须**——
# 窗口同时要装下这一次的回答（`max_tokens`）与估算误差，按 100% 判断等于永远晚一步。
_PRESEND_COMPACT_RATIO = 0.9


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
    # 模型上下文窗口（token）。**默认 0 = 关闭**，压缩仍只由 `compact_at × max_chars`
    # 的字符口径触发——与引入本字段之前逐字一致（见 DEC-002 口径 A）。
    # 只有 > 0 时才在发请求前按 token 估算提前压一次；它**不替代** `max_chars` 的字符
    # 裁剪，两套度量职责不重叠：字符预算决定"平时留多少历史"，token 窗口只决定
    # "这一次会不会装不下"。生产装配见 `platform/bootstrap` 的 `_turn_deps`。
    context_window_tokens: int = 0
    # 整轮总时长上限（秒）。**默认 None = 关闭**：不记 deadline、循环顶不检查，
    # 与引入本字段之前逐字一致（DEC-003 §6.3）。它与 `max_steps` 是**两个独立闸门**，
    # 谁先到谁结束——步数上限回答"还能试几次"，时间上限回答"这一轮已经花了多久"。
    # 生产装配见 `platform/bootstrap` 的 `_turn_deps`（唯一接线方向 Settings → AgentConfig）。
    turn_timeout_s: float | None = None


class AgentStatus(StrEnum):
    """Agent 现在在忙吗。

    缺它的后果很具体：外部（手机、语音、另一个会话）想投递消息时，只能靠**撞一次 409**
    才知道"它在跑"。那不是查询，是探测——探测失败还要重试，重试本身又是一次请求。
    """

    IDLE = "idle"
    RUNNING = "running"


def _compactor_for(config: AgentConfig) -> Compactor | None:
    """按配置造压缩器。`__init__` 与 `rebind` 共用，避免两处阈值算法各自漂移。"""
    if not config.compaction:
        return None
    return Compactor(
        threshold_chars=int(config.max_chars * config.compact_at),
        keep_chars=int(config.max_chars * config.compact_keep),
        retry=config.retry,
    )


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
        self._context = context or ContextBuilder(max_chars=self._config.max_chars)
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
        self._inbox = SteeringInbox()
        self._steps = 0
        self._running = False
        # 这个取消令牌是否已经被某一轮用过。见 `run_turn` 开头的那段判断。
        self._cancel_used = False
        # 已经入院的 system 文本。从日志恢复而不是从空开始：续接一个已有会话时，
        # 上一条 system 可能只是"差几分钟的前一天"，从空开始会白写一条一模一样的。
        self._admitted_system: str | None = log.last_system_text()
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
        self._compactor = _compactor_for(self._config)
        # token 记账 + 发前估算。没声明窗口时它照样逐步 `record`（成本是一次字段加法），
        # 但 `_drive` 里的估算分支整段跳过——默认路径零估算、零事件、零额外调用。
        self._meter = TokenMeter(context_window=self._config.context_window_tokens or None)
        # 本轮整轮的截止时刻（`time.monotonic()` 口径）。None = 没有时限。
        # 每轮在 `_run_turn` 里重算一次，不跨 turn 存活：`turn_timeout_s` 是"这一轮
        # 能花多久"，不是"这个会话总共能花多久"（跨 turn 预算属另一项决策）。
        self._turn_deadline: float | None = None

    # —— 属性 ——

    @property
    def session_id(self) -> str:
        return str(self._log.session_id)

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

    def send(self, text: str, *, kind: InboxKind = InboxKind.NEXT_TURN) -> InboxItem:
        return self._inbox.push(text, kind=kind)

    def steer(self, text: str) -> InboxItem:
        return self._inbox.push(text, kind=InboxKind.NEXT_STEP)

    def inject(self, text: str, *, source: str = "user") -> InboxItem:
        """入 next-step 队列，但**不唤醒**——调用方不因为它启动一个 turn。

        和 `steer` 的区别只在唤醒：`steer` 的语义是"我这句话很重要，你现在就看"，
        `inject` 是"顺便告诉你一件事，你忙完再说"。后者在空闲时不该凭空启动一轮
        （那会花一次模型调用去回答一句闲聊），而是在下一个**已被接纳**的 step 边界
        作为 user 消息进上下文。没有这个区分，任何通知都会把空闲的 agent 叫起来干活。
        """
        return self._inbox.push(text, kind=InboxKind.NEXT_STEP, source=source)

    def cancel(self, cause: CancelCause = CancelCause.USER, *, reason: str | None = None) -> None:
        self._cancel.cancel(cause, reason=reason)

    def rebind(
        self,
        *,
        executor: ToolExecutor | None = None,
        bus: TypedEventBus | None = None,
        config: AgentConfig | None = None,
        services: Mapping[str, object] | None = None,
    ) -> None:
        """常驻 Agent 在两个 turn 之间换掉**每轮参数**。

        为什么需要它：`bus` 是这一次的 SSE 通道，`executor` 带着这一次的权限档位与
        审批人，`config` 带着这一次的步数上限——它们都属于"这一轮"，而 log、inbox、
        已入院的 system 属于"这个会话"。常驻之后后者跨请求存活，前者必须能换，
        否则第二条请求会把事件发进一条已经关闭的 SSE 连接。

        运行中拒绝：换掉正在用的执行器，等于让同一次工具调用前后看到两套策略。
        """
        if self._running:
            raise AgentError(
                "cannot rebind a running agent",
                code=ErrorCode.CONFIG_INVALID,
            )
        if executor is not None:
            self._executor = executor
        if bus is not None:
            self._bus = bus
        if services is not None:
            # `goal` 由 Agent 自己造（与 log 一对一），装配层传进来的不能顶掉它。
            merged = dict(services)
            merged.setdefault("goal", self._goal)
            self._services = merged
        if config is not None:
            self._config = config
            self._compactor = _compactor_for(config)
            if not self._context_injected:
                self._context = ContextBuilder(max_chars=config.max_chars)
            # 与 `_compactor` 同一个模式：换配置就换掉所有**由配置派生**的对象。
            # 不换的后果很具体：窗口从 0 改成 4000 之后，meter 仍按"没有窗口"算压力，
            # 发前检查于是永远不触发——配置写着 4000，行为却是关的。
            # 代价（取舍）：`MeterSnapshot` 的累计量（calls / tokens）从这一轮起重新累计。
            # 接受的依据是**当前没有任何消费者读这些累计值**（`snapshot()` 全仓无调用方），
            # 而且"拿旧窗口算新请求的压力"是错的，比丢一份没人读的计数严重得多。
            # 将来若要出账单，必须改成"保留累计量、只换窗口"（同时调整 `context_pressure`，
            # 它同样依赖窗口）。
            self._meter = TokenMeter(context_window=config.context_window_tokens or None)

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

    async def _run_turn(self, items: list[InboxItem]) -> TurnResult:
        try:
            for item in items:
                self._log.user_message(item.text)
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
        self._turn_deadline = (
            None if turn_timeout_s is None else time.monotonic() + turn_timeout_s
        )
        # 授权记忆按 turn 清空：上一轮批准过"开灯"，不代表这一轮也批准。
        self._executor.begin_turn(turn)
        # 从执行器读，而不是从调用方再传一份：写进日志的档位必须就是真正生效的档位，
        # 两个来源迟早会不一致，而不一致时人只会相信日志。
        permission = str(self._executor.policy.mode)
        self._log.turn_start(turn, permission=permission)
        await self._log.flush(durable=True)
        await self._bus.emit(EVENT_TURN_START, TurnStarted(turn=turn, permission=permission))

        texts = [item.text for item in items]
        for source in self._sources:
            source.observe("\n\n".join(texts))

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
            ),
        )
        return result

    # —— 单个 turn 的驱动 ——

    async def _maybe_compact(self, spec: CallSpec, turn: int, *, force: bool = False) -> bool:
        """超过阈值就把最早的一段换成摘要。返回是否真的压掉了东西。

        `force=True` 用于"上游已经 400 说装不下"这种情况：跳过阈值与冷却。
        本地估算在这里不构成证据——它按字符算，网关按 token 算，代码类内容
        1 token 能装 3~4 个字符，估得越乐观，差得越远。重试的成本远小于
        整个 turn 失败：后者用户得自己重来一遍，还可能丢中间产出。

        失败一律放弃：摘要没生成出来却遮蔽了原文，等于把历史删了还假装压过。
        此时日志里少一条 compaction 事件，下一轮会再试——比让整个 turn 失败合理。
        """
        if self._compactor is None:
            return False
        if not force and turn < self._compact_resume_turn:
            return False
        nodes = fold_surface_nodes(self._log.events)
        plan = self._compactor.plan(nodes, force=force)
        if plan is None:
            return False
        try:
            result = await self._compactor.summarize(
                plan,
                llm=self._llm,
                spec=spec,
                cancel=self._cancel,
                session_id=self.session_id,
            )
        except Cancelled:
            raise
        except Exception:
            _LOGGER.warning(
                "compaction skipped: summarizer failed (session=%s turn=%s): %s",
                self.session_id,
                turn,
                _failure_detail(sys.exc_info()[1]),
                exc_info=True,
            )
            self._compact_resume_turn = turn + _COMPACT_COOLDOWN_TURNS
            return False

        # 收益不足就放弃：摘要和原文差不多长时，压缩只是把历史重写了一遍，
        # 不仅没省上下文，还多花一次调用、多丢一次细节。等历史再长一点再压。
        if len(result.summary) > plan.before_chars * _COMPACT_MIN_GAIN:
            _LOGGER.info(
                "compaction skipped: summary %d chars vs source %d (session=%s turn=%s)",
                len(result.summary),
                plan.before_chars,
                self.session_id,
                turn,
            )
            self._compact_resume_turn = turn + _COMPACT_COOLDOWN_TURNS
            return False

        event = self._log.compaction(
            result.summary,
            start_seq=plan.start_seq,
            end_seq=plan.end_seq,
            before_chars=plan.before_chars,
            model=spec.model,
            usage=result.usage,
        )
        await self._log.flush(durable=True)
        after = event.data.get("after_chars")
        await self._bus.emit(
            EVENT_COMPACTED,
            Compacted(
                turn=turn,
                units=plan.units,
                before_chars=plan.before_chars,
                after_chars=after if isinstance(after, int) else len(result.summary),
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
                _step_blocked(step, TypeError(f"{EVENT_AGENT_PRE_STEP} 返回了 {type(staged).__name__}"))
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
                    self._log.user_message(item.text)

                messages = self._messages(spec)
                # —— 发前检查（只在显式声明 token 窗口时启用，DEC-002 口径 A）——
                # 顺序是 `_messages → 估算 → 必要时强制压 → 重建 → build_request`：
                # 压完必须重新装配，否则发出去的还是那批撑爆窗口的消息。
                # `window <= 0` 时整段跳过：连 `estimate` 都不调用，默认行为零成本。
                window = self._config.context_window_tokens
                if window > 0 and not presend_compacted:
                    # 先置位再压：压失败也不在同 turn 重试，否则会变成一个"每步都试一次"
                    # 的死循环（摘要调用要钱，而上下文一点没短）。
                    presend_compacted = True
                    try:
                        estimated = self._meter.estimate(messages, tool_specs)
                    except Exception:
                        # fail-open：估算是纯计算，算不出来就照常发请求，退回 400 兜底。
                        # 让一次估算异常钉死整个会话，是拿"可能多一次往返"换"一定不可用"。
                        estimated = 0
                        _LOGGER.warning(
                            "token estimate failed, sending without pre-flight compaction "
                            "(session=%s turn=%s step=%s)",
                            self.session_id,
                            turn,
                            step,
                            exc_info=True,
                        )
                    if estimated > window * _PRESEND_COMPACT_RATIO:
                        _LOGGER.warning(
                            "prompt estimated at %s tokens > %.0f%% of window %s, "
                            "compacting before send (session=%s turn=%s step=%s)",
                            estimated,
                            _PRESEND_COMPACT_RATIO * 100,
                            window,
                            self.session_id,
                            turn,
                            step,
                        )
                        if await self._maybe_compact(spec, turn, force=True):
                            messages = self._messages(spec)
                request = self._llm.build_request(
                    spec, messages, tool_specs, session_id=self.session_id
                )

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
                        and self._compactor is not None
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
                self._log.assistant_message(folded.message, usage=folded.usage, model=spec.model)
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

    async def _run_tools(self, calls: Sequence[ToolCallBlock], turn: int, step: int) -> None:
        for call in calls:
            self._log.tool_call(call.id, call.name, call.arguments, turn=turn, step=step)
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
        runs = await self._executor.run_batch(list(calls), ctx)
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
            self._log.tool_result(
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
            )
            self._persist_state_change(run, turn=turn, step=step)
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
        built = self._context.build(fold_surface_nodes(self._log.events))
        if built.trimmed:
            self._log.context_trimmed(
                start_seq=built.dropped_seqs[0],
                end_seq=built.dropped_seqs[-1],
                before_chars=built.dropped_chars,
                units=built.dropped_units,
            )
            built = self._context.build(fold_surface_nodes(self._log.events))
        return list(built.messages)

    def _system_text(self, spec: CallSpec) -> str:
        blocks = [block for source in self._sources if (block := source.contribute()) is not None]
        system = self._prompt.build(
            PromptContext(
                cwd=str(self._log.meta.cwd or ""),
                model=spec.model,
                provider=spec.provider,
                # 只到日期。带 %H:%M 会让 system 每分钟变一次，而 system 在最前面，
                # 一变就把整条前缀缓存作废——这正是 prompt.py 自己文档里要求避免的事。
                # 一天一变是可接受的代价；"现在几点"属于 per-step 上下文，见 ENGINE_GAP §5。
                now=self._clock.now().strftime("%Y-%m-%d"),
                platform=f"{platform_module.system()} {platform_module.release()}",
                sources=tuple(blocks),
                extra_rules=self._extra_rules,
                goal_note=self._goal_note(),
                drift_note=self._drift_note,
                step_notes=self._step_notes,
            )
        )
        return system.text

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
        self._log.assistant_message(folded.message, usage=folded.usage, model=spec.model)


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
