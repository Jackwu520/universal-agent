"""Agent Loop。

不是 `while True: llm()`。一个 turn 的结构是：

    turn/start
      └─ step/start
           ├─ 消费 next-step 输入（人可以在工具执行间隙插话）
           ├─ 组装 context（system + surface，带预算裁剪）
           ├─ LLM 流（带重试）→ 折叠成 assistant/message 并落盘
           ├─ 无工具调用 → step/end → turn/end{completed}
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
import platform as platform_module
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from pydantic import Field

from universal_agent.kernel.cancel import CancelCause, Cancelled, CancelToken
from universal_agent.kernel.clock import Clock, SystemClock
from universal_agent.kernel.errors import AgentError, ErrorCode, as_agent_error
from universal_agent.kernel.events import TypedEventBus
from universal_agent.kernel.todo import TodoItem
from universal_agent.llm.fold import fold_chunks
from universal_agent.llm.registry import CallSpec, LlmRegistry, ModelSelection
from universal_agent.llm.retry import RetryPolicy, RetryRecord, stream_with_retry
from universal_agent.llm.types import (
    FinishChunk,
    FinishReason,
    JsonValue,
    Message,
    StreamChunk,
    StrictModel,
    SystemMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    Usage,
)
from universal_agent.runtime.context import ContextBuilder
from universal_agent.runtime.events import (
    EVENT_ASSISTANT,
    EVENT_CHUNK,
    EVENT_STEP_START,
    EVENT_TOOL_FINISH,
    EVENT_TOOL_START,
    EVENT_TURN_END,
    EVENT_TURN_START,
    AssistantEmitted,
    ChunkEmitted,
    StepStarted,
    ToolFinished,
    ToolStarted,
    TurnFinished,
    TurnStarted,
)
from universal_agent.runtime.inbox import InboxItem, InboxKind, SteeringInbox
from universal_agent.runtime.prompt import ContextSource, PromptBuilder, PromptContext
from universal_agent.session.events import TurnEndReason
from universal_agent.session.log import SessionLog
from universal_agent.tools.executor import ToolExecutor, ToolRun
from universal_agent.tools.types import ToolContext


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


@dataclass(slots=True)
class AgentConfig:
    max_steps: int = 24
    max_chars: int = 160_000
    retry: RetryPolicy = field(default_factory=RetryPolicy)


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
    ) -> None:
        self._log = log
        self._llm = llm
        self._executor = executor
        self._prompt = prompt or PromptBuilder()
        self._config = config or AgentConfig()
        self._context = context or ContextBuilder(max_chars=self._config.max_chars)
        self._bus = bus or TypedEventBus()
        self._selection = selection
        self._sources = tuple(sources)
        self._services: dict[str, object] = dict(services or {})
        self._cancel = cancel or CancelToken()
        self._clock = clock or SystemClock()
        self._inbox = SteeringInbox()
        self._steps = 0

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

    # —— 输入 ——

    def send(self, text: str, *, kind: InboxKind = InboxKind.NEXT_TURN) -> InboxItem:
        return self._inbox.push(text, kind=kind)

    def steer(self, text: str) -> InboxItem:
        return self._inbox.push(text, kind=InboxKind.NEXT_STEP)

    def cancel(self, cause: CancelCause = CancelCause.USER, *, reason: str | None = None) -> None:
        self._cancel.cancel(cause, reason=reason)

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
        try:
            for item in items:
                self._log.user_message(item.text)
        except Exception:
            # 写不进日志等于用户的话没成为事实：放回队列，让调用方看见错误。
            self._inbox.return_items(items)
            raise

        self._steps = 0
        turn = self._log.last_turn() + 1
        # 从执行器读，而不是从调用方再传一份：写进日志的档位必须就是真正生效的档位，
        # 两个来源迟早会不一致，而不一致时人只会相信日志。
        permission = str(self._executor.policy.mode)
        self._log.turn_start(turn, permission=permission)
        await self._log.flush(durable=True)
        await self._bus.emit(EVENT_TURN_START, TurnStarted(turn=turn, permission=permission))

        for source in self._sources:
            source.observe("\n\n".join(item.text for item in items))

        spec = self._llm.prepare(self._selection)
        result = await self._drive(turn, spec)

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

    async def _drive(self, turn: int, spec: CallSpec) -> TurnResult:
        tool_specs = self._executor.registry.schemas()
        usage = Usage()
        parts: list[str] = []
        interrupted = False

        try:
            while self._steps < self._config.max_steps:
                self._steps += 1
                step = self._steps
                self._log.step_start(turn, step)
                await self._bus.emit(EVENT_STEP_START, StepStarted(turn=turn, step=step))

                for item in self._inbox.claim_step():
                    self._log.user_message(item.text)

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
                        error=error or {"code": str(ErrorCode.LLM_BAD_RESPONSE), "message": "llm error"},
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

                if not calls:
                    self._log.step_end(turn, step, finish=str(folded.finish))
                    return TurnResult(
                        turn=turn,
                        reason=TurnEndReason.COMPLETED,
                        steps=step,
                        text="".join(parts),
                        usage=usage,
                    )

                await self._run_tools(calls, turn, step)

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
            self._log.tool_call(
                call.id, call.name, call.arguments, turn=turn, step=step
            )
            self._log.tool_start(call.id, turn=turn, step=step)
            await self._bus.emit(
                EVENT_TOOL_START,
                ToolStarted(
                    turn=turn, step=step, tool_call_id=call.id, name=call.name,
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
            message = ToolResultMessage(
                tool_call_id=call.id,
                content=[TextBlock(text=run.outcome.content)],
                is_error=run.outcome.is_error,
            )
            self._log.tool_result(
                message,
                code=run.outcome.code,
                duration_ms=run.duration_ms,
                value=run.outcome.value,
            )
            self._persist_state_change(run, turn=turn, step=step)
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

    # —— 组装 ——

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
        return self._context.build(self._system(spec), self._log.surface())

    def _system(self, spec: CallSpec) -> SystemMessage:
        blocks = [block for source in self._sources if (block := source.contribute()) is not None]
        return self._prompt.build(
            PromptContext(
                cwd=str(self._log.meta.cwd or ""),
                model=spec.model,
                provider=spec.provider,
                now=self._clock.now().strftime("%Y-%m-%d %H:%M %Z"),
                platform=f"{platform_module.system()} {platform_module.release()}",
                sources=tuple(blocks),
            )
        )

    async def _on_retry(self, record: RetryRecord, turn: int, step: int) -> None:
        self._log.llm_retry(
            record.attempt, record.delay, record.code, record.message, turn=turn, step=step
        )
        await self._bus.emit("agent/retry", record)

    def _persist_partial(
        self, chunks: Sequence[StreamChunk], turn: int, step: int, spec: CallSpec, reason: FinishReason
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


__all__ = ["Agent", "AgentConfig", "TurnResult", "new_call_id"]
