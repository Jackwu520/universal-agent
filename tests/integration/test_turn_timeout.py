"""整轮总时限（`AgentConfig.turn_timeout_s`）。

守五件事：

1. **默认关闭。** `None` 时不记 deadline、不检查，多步 turn 照旧跑完——与引入本字段
   之前逐字一致（`DEC-003 §6.3`）。
2. **到点就收尾。** 超时写 `turn/end{reason=blocked, error.code=TURN_TIMEOUT}`，
   而不是让 turn 永远停在 `RUNNING` 把 resident 槽位占满（G10）。
3. **不进入新步。** 检查点在 `_enter_step` 与 `step/start` **之前**，因此不存在
   "有 `step/start` 没有 `step/end`"的半个 step（`DEC-003 §6.2`）。
4. **取消优先。** 时限到的同一刻已被取消时，结果是 `aborted` 而不是 `TURN_TIMEOUT`。
5. **resident 真的被释放。** 超时之后 `agent.status` 回到 `IDLE`——否则
   `_evict_residents()` 永远淘汰不到它，这正是"僵尸会话占满槽位"的机制。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.contracts.types import (
    FinishChunk,
    FinishReason,
    LlmRequest,
    StreamChunk,
)
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.intelligence.routing.retry import RetryPolicy
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.cancel import CancelCause, CancelToken
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentConfig, AgentStatus
from universal_agent.agent.runtime.state.events import (
    EVENT_AGENT_TURN_STOPPING,
    TurnStopDecision,
    TurnStopGate,
)
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.definitions import build_default_tools
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace
from universal_agent.security.policy.permission import DangerLevel, PermissionMode, Policy

SELECTION = ModelSelection(provider="fake", model="test-model")


class NapArgs(BaseModel):
    seconds: float


async def _nap(_ctx: ToolContext, args: NapArgs) -> ToolOutcome:
    """真的睡一小会。时限判的是 `time.monotonic()`，假时钟骗不到它。"""
    await asyncio.sleep(args.seconds)
    return ToolOutcome(content=f"slept {args.seconds}")


NAP = ToolDefinition(
    name="nap",
    description="sleep for a moment",
    args_model=NapArgs,
    handler=_nap,
    danger=DangerLevel.READ,
    concurrency_safe=True,
)


class Harness:
    """最小的 Agent 装配：真实 `Agent` + 一个能真的慢下来的工具。"""

    def __init__(
        self,
        tmp_path: Path,
        script: list[Any] | None = None,
        *,
        adapter: object | None = None,
        cancel: CancelToken | None = None,
        max_steps: int = 8,
        turn_timeout_s: float | None = None,
        request_timeout_s: float | None = None,
        config: AgentConfig | None = None,
    ) -> None:
        self.tmp_path = tmp_path
        self.script = script or []
        self.adapter = adapter
        self.cancel = cancel
        self.max_steps = max_steps
        self.turn_timeout_s = turn_timeout_s
        self.request_timeout_s = request_timeout_s
        self.config = config

    async def build(
        self, script: list[Any] | None = None
    ) -> tuple[Agent, Any, SessionLog, TypedEventBus]:
        clock = FrozenClock()
        store = JsonlStore(self.tmp_path / "sessions")
        log = await SessionLog.create(
            store, clock, session_id=new_session_id(), cwd=str(self.tmp_path)
        )
        llm_adapter: Any = (
            self.adapter
            if self.adapter is not None
            else FakeLlm(self.script if script is None else script)
        )
        llm = LlmRegistry()
        llm.register(llm_adapter, name="fake", make_default=SELECTION)

        bus = TypedEventBus()
        execution = LocalExecution(Workspace(self.tmp_path))
        registry = ToolRegistry()
        registry.extend(build_default_tools(execution))
        registry.register(NAP)
        executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=clock, bus=bus)
        agent = Agent(
            log=log,
            llm=llm,
            executor=executor,
            bus=bus,
            selection=SELECTION,
            clock=clock,
            cancel=self.cancel,
            config=self.config if self.config is not None else self._config(),
        )
        return agent, llm_adapter, log, bus

    def _config(self) -> AgentConfig:
        return AgentConfig(
            max_steps=self.max_steps,
            # 关掉退避：这一组测的是时间口径，不是重试节奏。
            retry=RetryPolicy(
                max_attempts=1,
                base_delay=0.0,
                max_delay=0.0,
                request_timeout_s=self.request_timeout_s,
            ),
            turn_timeout_s=self.turn_timeout_s,
        )


class CancelOnOpen:
    """流一开始就取消 agent：最真实的"用户按了停止"那一刻。

    刻意让 `request_timeout_s` 同时武装着——它证明取消压过时限。
    """

    name = "fake"

    def __init__(self, token: CancelToken) -> None:
        self._token = token
        self.calls = 0

    def stream(
        self, request: LlmRequest, *, cancel: CancelToken | None = None
    ) -> AsyncIterator[StreamChunk]:
        self.calls += 1
        token = self._token

        async def run() -> AsyncIterator[StreamChunk]:
            token.cancel(CancelCause.USER)
            token.raise_if_cancelled()  # 与真实 adapter 同构：先看令牌，再发请求
            await asyncio.sleep(30)  # pragma: no cover - 取消之后永远到不了
            yield FinishChunk(reason=FinishReason.STOP)  # pragma: no cover

        return run()


def types_of(log: SessionLog) -> list[SessionEventType]:
    return [
        event.type
        for event in log.events
        if event.type not in (SessionEventType.SESSION_CREATED, SessionEventType.SYSTEM_MESSAGE)
    ]


def _nap_script(steps: int, *, nap_s: float) -> list[Any]:
    return [tool_stream([(f"call_{index}", "nap", {"seconds": nap_s})]) for index in range(steps)]


async def _timed_out_turn(
    tmp_path: Path, *, nap_s: float = 0.1, turn_timeout_s: float = 0.15, max_steps: int = 5
) -> tuple[Agent, Any, SessionLog, Any]:
    harness = Harness(
        tmp_path,
        _nap_script(max_steps, nap_s=nap_s),
        max_steps=max_steps,
        turn_timeout_s=turn_timeout_s,
    )
    agent, adapter, log, _bus = await harness.build()
    agent.send("把这件事做完")
    result = await agent.run_turn()
    return agent, adapter, log, result


# —— T1：默认关闭 ——


async def test_no_turn_timeout_keeps_the_old_multi_step_path(tmp_path: Path) -> None:
    """**不配** `turn_timeout_s`（走默认值）：不记 deadline，多步 turn 照旧跑完。

    刻意不传这个字段，而不是显式传 `None`：`DEC-003 §6.3` 的承诺是"默认关闭"，
    默认值本身被改成任何"立刻到期的数"都算违约，这条断言必须能看见它。
    """
    config = AgentConfig(
        max_steps=5,
        retry=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0),
    )
    harness = Harness(
        tmp_path,
        [tool_stream([("call_0", "nap", {"seconds": 0.02})]), text_stream("好了")],
        config=config,
    )
    agent, adapter, log, _bus = await harness.build()

    assert config.turn_timeout_s is None
    agent.send("跑两步")
    result = await agent.run_turn()

    assert result is not None
    assert result.reason is TurnEndReason.COMPLETED
    assert result.error is None
    assert result.steps == 2
    assert adapter.calls == 2
    # 没有时限 = 没有 deadline。有值就说明默认路径上多记了一笔"看不见的时间"。
    assert agent._turn_deadline is None
    seq = types_of(log)
    assert seq.count(SessionEventType.STEP_START) == seq.count(SessionEventType.STEP_END) == 2
    assert str(ErrorCode.TURN_TIMEOUT) not in str(log.events[-1].data)


# —— T2：整轮超时 ——


async def test_turn_is_blocked_with_turn_timeout_when_the_deadline_passes(
    tmp_path: Path,
) -> None:
    """每个 step 都真睡 0.1s，整轮上限 0.15s → 第二步之后必被拦下。"""
    agent, adapter, _log, result = await _timed_out_turn(tmp_path)

    assert result is not None
    assert result.reason is TurnEndReason.BLOCKED
    assert result.error is not None
    assert result.error["code"] == str(ErrorCode.TURN_TIMEOUT)
    # 不是"步数用尽"（那是 UNKNOWN + step budget exhausted）：两个闸门必须可区分。
    assert "exceeded" in str(result.error["message"])
    assert 0 < result.steps < 5
    assert adapter.calls == result.steps
    assert agent._turn_deadline is not None


# —— T3：超时那一步不产生 step/start ——


async def test_the_step_that_times_out_never_opens(tmp_path: Path) -> None:
    """`step/start` 与 `step/end` 数量必须相等：超时不许留下半个 step。"""
    _agent, _adapter, log, result = await _timed_out_turn(tmp_path)
    seq = types_of(log)

    assert result is not None
    starts = seq.count(SessionEventType.STEP_START)
    ends = seq.count(SessionEventType.STEP_END)
    assert starts == ends == result.steps
    # 被掐掉的那一步连 start 都没有——它在 `_enter_step` 之前就被拦下了。
    assert starts < 5
    # turn/end 如实记下原因与码，用户从日志里能看出"这一轮是被时间掐掉的"。
    assert seq[-1] is SessionEventType.TURN_END
    assert log.events[-1].data["reason"] == str(TurnEndReason.BLOCKED)
    assert log.events[-1].data["error"]["code"] == str(ErrorCode.TURN_TIMEOUT)


# —— T6：取消优先 ——


async def test_cancel_wins_over_the_request_deadline(tmp_path: Path) -> None:
    """流被取消，同时请求级时限也武装着 → `aborted`，不是 `LLM_TIMEOUT`。"""
    token = CancelToken()
    adapter = CancelOnOpen(token)
    harness = Harness(
        tmp_path,
        adapter=adapter,
        cancel=token,
        max_steps=3,
        turn_timeout_s=30.0,
        request_timeout_s=30.0,
    )
    agent, _adapter, log, _bus = await harness.build()

    agent.send("开始")
    result = await agent.run_turn()

    assert result is not None
    assert result.reason is TurnEndReason.ABORTED
    assert result.cancel_cause == str(CancelCause.USER)
    assert result.error is None
    # 一步都没跑完：取消发生在流里，step_end 却是补齐的（不变量 3）。
    seq = types_of(log)
    assert seq.count(SessionEventType.STEP_START) == seq.count(SessionEventType.STEP_END) == 1
    assert log.events[-1].data["reason"] == str(TurnEndReason.ABORTED)


async def test_cancel_beats_the_turn_deadline_at_the_loop_top(tmp_path: Path) -> None:
    """时限与取消同时成立（循环顶那一次检查）→ `aborted`，不是 `TURN_TIMEOUT`。

    构造：NUDGE 让"模型说完了"这一步不结束 turn；策略在返回之前把时钟推过
    整轮上限**并且**取消令牌。下一步的循环顶于是两个条件同时为真——
    `DEC-003 §4.3` 要求取消赢。
    """
    harness = Harness(
        tmp_path,
        [text_stream("做完了"), text_stream("还没")],
        max_steps=4,
        turn_timeout_s=0.25,
    )
    agent, _adapter, log, bus = await harness.build()
    token = agent.cancel_token

    async def nudge(gate: TurnStopGate) -> TurnStopGate:
        await asyncio.sleep(0.3)  # 推过 0.25s 的整轮上限
        token.cancel(CancelCause.USER)
        return replace(gate, decision=TurnStopDecision.NUDGE, notes=("继续",))

    bus.on(EVENT_AGENT_TURN_STOPPING, nudge)
    agent.send("做到我说停为止")
    result = await agent.run_turn()

    assert result is not None
    assert result.reason is TurnEndReason.ABORTED
    assert result.cancel_cause == str(CancelCause.USER)
    assert result.error is None
    seq = types_of(log)
    # 仍然是收尾干净的一轮：一个 step 进得去也出得来，turn/end 落在 aborted。
    assert seq.count(SessionEventType.STEP_START) == seq.count(SessionEventType.STEP_END)
    assert log.events[-1].data["reason"] == str(TurnEndReason.ABORTED)


# —— T9：resident 释放 ——


async def test_agent_returns_to_idle_after_a_timeout(tmp_path: Path) -> None:
    """超时之后 `status` 必须回 `IDLE`，否则 resident 永远淘汰不掉。

    只断言 `BLOCKED + IDLE` 是**没有鉴别力**的：步数用尽也写 `BLOCKED`、也是
    `IDLE`。所以这里同时钉住"这一轮是被**时间**掐掉的"（`error.code` 与
    `steps < max_steps`）——否则把整轮时限关掉（`_turn_deadline` 恒 `None`）时
    这条测试照样会绿，等于什么也没守住。
    """
    agent, _adapter, _log, result = await _timed_out_turn(tmp_path)

    assert result is not None
    assert result.reason is TurnEndReason.BLOCKED
    # 只有真超时才成立的三条：步数用尽走的是 `UNKNOWN + step budget exhausted`。
    assert result.error is not None
    assert result.error["code"] == str(ErrorCode.TURN_TIMEOUT)
    assert 0 < result.steps < 5, "跑满 max_steps 说明不是被时间掐掉的"
    assert agent.status is AgentStatus.IDLE


async def test_step_budget_exhaustion_marks_partial_with_dedicated_code(tmp_path: Path) -> None:
    """P1-4：步数耗尽不得把半截文本当正常结果返回。

    - `reason=BLOCKED` 且 `partial=True`（调用方不得当成品答案）；
    - `error.code` 用专用码，不再是 UNKNOWN。
    """
    config = AgentConfig(
        max_steps=1,
        retry=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0),
    )
    harness = Harness(
        tmp_path,
        [
            tool_stream([("call_a", "nap", {"seconds": 0.01})]),
            tool_stream([("call_b", "nap", {"seconds": 0.01})]),
        ],
        config=config,
    )
    agent, _adapter, _log, _bus = await harness.build()
    agent.send("做两件事")
    result = await agent.run_turn()

    assert result is not None
    assert result.reason is TurnEndReason.BLOCKED
    assert result.partial is True, "非完成结束必须标 partial"
    assert result.error is not None
    assert result.error["code"] == str(ErrorCode.TURN_STEP_BUDGET_EXHAUSTED)
    assert "UNKNOWN" != str(result.error["code"])
