"""Agent 循环的支撑职责（R1-08 内部拆分）。

loop.py 聚焦任务书规定的九步核心（接受输入→终止处理）；本模块承接
非核心职责的既有实现：上下文诊断与预算报告（观测）、任务状态渲染与
记忆召回（认知投影）、回合结果记录（会话事实）、压缩调度（上下文
维护）与计划便签。方法体与搬移前逐字一致，`Agent(AgentSupport)` 组合
后公开接口不变；后续再把各块函数化移交对应功能域。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import Field

from universal_agent.agent.runtime_config import AgentConfig
from universal_agent.agent.runtime_events import (
    EVENT_COMPACTED,
    Compacted,
)
from universal_agent.context.builder import (
    BuiltContext,
)
from universal_agent.context.compact import (
    Compactor,
    carry_protected,
    carry_unfinished,
)
from universal_agent.context.task_state import (
    TaskStateBudgetError,
    build_strategy_hint,
    render_task_state,
    todos_mirror_plan,
)
from universal_agent.kernel.cancel import (
    Cancelled,
)
from universal_agent.kernel.errors import (
    AgentError,
    ErrorCode,
)
from universal_agent.kernel.todo import (
    TodoItem,
    TodoStatus,
)
from universal_agent.memory.retrieval import (
    render_recall_page,
    search_records,
)
from universal_agent.model.meter import (
    effective_input_budget,
)
from universal_agent.model.prompt import (
    BuiltPrompt,
)
from universal_agent.model.registry import (
    CallSpec,
    ModelCapability,
)
from universal_agent.model.types import (
    JsonValue,
    Message,
    StrictModel,
    TextBlock,
    ToolResultMessage,
    Usage,
)
from universal_agent.session.events import (
    SessionEventType,
    SurfaceReplace,
    TurnEndReason,
)
from universal_agent.session.projection import latest_todos
from universal_agent.session.repair import TOOL_OUTCOME_UNKNOWN
from universal_agent.session.surface import fold_surface_nodes
from universal_agent.task.memory.render import (
    TaskRecord,
    TaskSnapshot,
)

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
# 计划进 system 的预算。`plan_note` 落在**不可裁剪**的容器里（system 免疫压缩与
# 裁剪），所以它必须自己有界：一份 200 项的计划否则会变成每一步、每一轮、永久的
# 200 行税，而没有任何机制能把它收回来。
PLAN_NOTE_MAX_ITEMS = 30
PLAN_NOTE_MAX_CHARS = 2_000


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


# 摘要请求的默认输出上限，与 `Compactor.summary_tokens` 的默认值保持一致。
_SUMMARY_OUTPUT_TOKENS = 3_072


_DEFAULT_SAFETY_RATIO = 0.05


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


class AgentSupport:
    """Agent 的支撑职责 Mixin；由 `agent.loop.Agent` 继承（不单独实例化）。

    CLEAN-04：本 Mixin 方法体引用的装配属性与 Agent 方法在 `Agent.__init__` /
    `Agent` 上定义（`Agent(AgentSupport)`）。这里集中声明**类型契约**——属性为
    纯注解、方法为签名声明（运行时全部被子类实现覆盖；`_RAW_*` 为 Agent 类
    常量）。签名必须与 `agent/loop.py` 中的实现保持一致。
    """

    if TYPE_CHECKING:
        from universal_agent.context.task_state import RenderedTaskState
        from universal_agent.experience.watch import ExperienceWatcher
        from universal_agent.kernel.bus import TypedEventBus
        from universal_agent.kernel.cancel import CancelToken
        from universal_agent.kernel.clock import Clock
        from universal_agent.model.meter import TokenMeter
        from universal_agent.model.prompt import BuiltPrompt
        from universal_agent.model.registry import BudgetDecision, CallSpec, LlmRegistry
        from universal_agent.session.goal import SessionGoalService
        from universal_agent.session.log import SessionLog
        from universal_agent.task.memory.render import (
            TaskMemoryService,
            TaskSnapshot,
        )
        from universal_agent.tool.executor import ToolExecutor

    # —— Agent 类常量 ——

    _RAW_EVENT_TYPES: ClassVar[frozenset[SessionEventType]]
    _RAW_PAGE_CHARS: ClassVar[int]
    _RAW_SECRET_RE: ClassVar[re.Pattern[str]]

    # —— 装配属性（Agent.__init__ 挂载） ——

    _log: SessionLog
    _llm: LlmRegistry
    _executor: ToolExecutor
    _config: AgentConfig
    _bus: TypedEventBus
    _cancel: CancelToken
    _clock: Clock
    _goal: SessionGoalService
    _task_memory: TaskMemoryService
    _meter: TokenMeter
    _watcher: ExperienceWatcher | None
    _compactor: Compactor | None
    _task_state_cache: tuple[tuple[object, ...], RenderedTaskState] | None
    _services: dict[str, object]
    _steps: int
    _turn_user_text: str
    _admitted_system: str | None
    _compaction_stats: dict[str, int]
    _last_estimated_input: int | None
    _last_guard_decision: BudgetDecision | None
    _last_guard_window: int | None
    _last_prompt: BuiltPrompt | None
    _last_compaction_end_seq: int | None
    _compact_resume_turn: int
    _diag_sig: tuple[object, ...] | None
    _usage_key: tuple[object, ...] | None
    _budget_state: tuple[bool, tuple[str, ...]] | None

    # —— Agent 方法/property 契约（实现在 agent.loop.Agent） ——

    @property
    def session_id(self) -> str:
        raise NotImplementedError

    def _task_archive_boundary(self) -> int:
        raise NotImplementedError

    def _visible_summary_seq(self) -> int | None:
        raise NotImplementedError

    def _visible_summary_start_seq(self) -> int | None:
        raise NotImplementedError

    def _visible_summary_body(self) -> str | None:
        raise NotImplementedError

    def _requirements_projection(self) -> str:
        raise NotImplementedError

    def _pending_side_effects(self, *, turn: int) -> list[str]:
        raise NotImplementedError

    def _original_task_request(self, snap: TaskSnapshot) -> tuple[str | None, int | None]:
        raise NotImplementedError

    @classmethod
    def _recall_source_kind(
        cls,
        source: Mapping[str, object],
        *,
        status: str = "active",
        event_raw: bool = False,
    ) -> str:
        raise NotImplementedError

    @staticmethod
    def _recall_source_caveat(kind: str) -> str:
        raise NotImplementedError

    def _effective_capability(self, spec: CallSpec) -> ModelCapability:
        raise NotImplementedError

    def _summary_budget_decision(self, spec: CallSpec) -> BudgetDecision:
        raise NotImplementedError

    def _system_prompt(self, spec: CallSpec) -> BuiltPrompt:
        raise NotImplementedError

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
            from universal_agent.experience.origin import (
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

    def _unified_task_for_session(self) -> Any | None:
        """当前会话绑定的活动统一任务；无服务/无任务/异常 → None（供权威上下文去重）。"""
        service = self._services.get("unified_task")
        if service is None:
            return None
        try:
            return service.current_for_session(self.session_id)  # type: ignore[attr-defined]
        except Exception:
            return None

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
            utask = self._unified_task_for_session()
            req_version = (
                getattr(utask, "requirements_version", None) if utask is not None else None
            )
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
                "value": {
                    "seq": seq,
                    "task_id": task_id,
                    "total_chars": 0,
                    "source_type": "event_raw",
                },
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
                "value": {
                    "seq": seq,
                    "task_id": task_id,
                    "archived": True,
                    "source_type": "event_raw",
                },
            }
        try:
            message = event.message()
        except Exception:
            return {
                "content": f"seq:{seq} 的事件内容无法读取（记录已损坏或格式不兼容）。",
                "is_error": False,
                "value": {
                    "seq": seq,
                    "task_id": task_id,
                    "corrupt": True,
                    "source_type": "event_raw",
                },
            }
        text = getattr(message, "text", "") or ""
        text = self._RAW_SECRET_RE.sub(r"\1\2\3***", text)
        if not text:
            return {
                "content": f"seq:{seq} 没有可回查的文本内容。",
                "is_error": False,
                "value": {
                    "seq": seq,
                    "task_id": task_id,
                    "total_chars": 0,
                    "source_type": "event_raw",
                },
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
            replaced_ranges={
                event.seq: (event.surface.start_seq, event.surface.end_seq)
                for event in self._log.events
                if isinstance(event.surface, SurfaceReplace)
            },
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
                system_prefix=(self._admitted_system if self._config.summary_warm_prefix else None),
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
        if todos_mirror_plan(items, self._unified_task_for_session()):
            # R04：Todo 与正式 DAG 计划精确对应（同一份计划）时由 UnifiedTask 权威块呈现，
            # 不再重复；不对应 DAG 的会话内规划与轻量任务仍保留 Todo 计划。
            return None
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
            "task": (prompt.group_chars("task") if prompt is not None else 0)
            + built.task_chars
            + built.snapshot_chars,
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
