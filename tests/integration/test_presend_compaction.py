"""发前压缩（`AgentConfig.context_window_tokens`）的端到端契约测试。

本文件守三件事，每件坏掉时都不会报错，只会"悄悄变成另一种行为"：

1. **零配置必须零变化**：不声明窗口时，压缩、请求内容、事件流都要与引入该字段之前
   逐字一致——包括"一次估算都不调用"（估算有成本，也不该在没被要求时产生日志）；
2. **声明窗口后要提前压**：在 `build_request` 之前就压，而不是等上游 400 打回；
3. **压不动不许阻塞**：摘要失败 → 请求照发，且每 turn 最多试一次（不能形成
   "每步都摘一次要"的花钱循环）。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.contracts.meter import TokenMeter
from universal_agent.agent.intelligence.contracts.types import AssistantMessage, TextBlock
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.intelligence.routing.retry import RetryPolicy
from universal_agent.agent.kernel.exceptions.errors import ErrorCode, LlmError
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentConfig
from universal_agent.extensions.capabilities.tools.definitions import build_default_tools
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace
from universal_agent.security.policy.permission import PermissionMode, Policy

SELECTION = ModelSelection(provider="fake", model="test-model")
START = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

# 40 组问答的估算约 6.3k token（含 13 个工具 schema）。窗口取 4k 时 0.9×4000=3600
# 一定被越过，而字符口径（max_chars=200_000）在这个体量下绝不会触发——
# 于是"压了没有"只能来自发前检查，不可能来自别处。
_LONG_HISTORY = 40
_SMALL_WINDOW = 4_000


def _no_retry() -> RetryPolicy:
    return RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0)


class Harness:
    def __init__(
        self,
        tmp_path: Path,
        script: list[object],
        *,
        context_window_tokens: int | None = 0,
        history: int = _LONG_HISTORY,
        max_chars: int = 200_000,
    ) -> None:
        self.tmp_path = tmp_path
        self.script = script
        self.context_window_tokens = context_window_tokens
        self.history = history
        self.max_chars = max_chars

    async def build(self) -> tuple[Agent, FakeLlm, SessionLog]:
        clock = FrozenClock(start=START)
        log = await SessionLog.create(
            JsonlStore(self.tmp_path / "sessions"),
            clock,
            session_id=new_session_id(),
            cwd=str(self.tmp_path),
        )
        for index in range(self.history):
            log.user_message(f"第 {index} 个问题：" + "背景说明" * 20)
            log.assistant_message(
                AssistantMessage(content=[TextBlock(text=f"第 {index} 个回答：" + "细节" * 40)])
            )
        await log.flush(durable=True)

        fake = FakeLlm(self.script)  # type: ignore[arg-type]
        llm = LlmRegistry()
        llm.register(fake, name="fake", make_default=SELECTION)

        execution = LocalExecution(Workspace(self.tmp_path))
        registry = ToolRegistry()
        registry.extend(build_default_tools(execution))
        executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=clock)

        config = AgentConfig(max_chars=self.max_chars, retry=_no_retry(), compaction=True)
        if self.context_window_tokens is not None:
            config.context_window_tokens = self.context_window_tokens
        agent = Agent(
            log=log,
            llm=llm,
            executor=executor,
            selection=SELECTION,
            clock=clock,
            config=config,
        )
        return agent, fake, log


def _compaction_events(log: SessionLog) -> list:
    return [event for event in log.events if event.type is SessionEventType.COMPACTION]


def _summary_requests(fake: FakeLlm) -> list:
    """摘要请求的特征：prompt 里带"对话记录"（见 `Compactor.SUMMARY_PROMPT`）。"""
    return [request for request in fake.requests if "对话记录" in request.messages[0].text]


async def test_zero_window_keeps_baseline_behaviour(tmp_path: Path) -> None:
    """`context_window_tokens=0`：不压缩、请求条数与基线一致、turn 正常 COMPLETED。"""
    # 两个 harness 用**同一个 cwd**：system 里带工作目录，换目录会让"请求逐条对齐"
    # 这条断言因为无关原因红掉。会话 id 不同，日志文件不会互相覆盖。
    baseline_agent, baseline_fake, baseline_log = await Harness(
        tmp_path, [text_stream("好的")], context_window_tokens=None
    ).build()
    baseline_agent.send("继续")
    baseline_result = await baseline_agent.run_turn()

    agent, fake, log = await Harness(
        tmp_path, [text_stream("好的")], context_window_tokens=0
    ).build()
    agent.send("继续")
    result = await agent.run_turn()

    assert baseline_result is not None and baseline_result.reason is TurnEndReason.COMPLETED
    assert result is not None and result.reason is TurnEndReason.COMPLETED

    # 一次对话调用，没有摘要调用。
    assert fake.calls == baseline_fake.calls == 1
    assert _summary_requests(fake) == []
    # 请求逐条对齐：历史条数、system 内容、工具集都不能因为多了个开关而变化。
    assert len(fake.requests[0].messages) == len(baseline_fake.requests[0].messages)
    assert fake.requests[0].messages[0].text == baseline_fake.requests[0].messages[0].text
    assert [tool.name for tool in fake.requests[0].tools] == [
        tool.name for tool in baseline_fake.requests[0].tools
    ]
    # 零事件：既不压缩也不裁剪。
    assert _compaction_events(log) == []
    assert _compaction_events(baseline_log) == []
    assert [event for event in log.events if event.type is SessionEventType.CONTEXT_TRIMMED] == []


async def test_zero_window_never_calls_estimate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """窗口为 0 时 `estimate` 一次都不被调用——默认路径零成本，不是"算完丢掉"。"""
    calls: list[int] = []
    original = TokenMeter.estimate

    def spy(self: TokenMeter, messages: object, tools: object = ()) -> int:
        calls.append(1)
        return original(self, messages, tools)  # type: ignore[arg-type]

    monkeypatch.setattr(TokenMeter, "estimate", spy)
    agent, _fake, _log = await Harness(tmp_path, [text_stream("好的")]).build()
    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert calls == []


async def test_small_window_compacts_before_send(tmp_path: Path) -> None:
    """声明窗口后：**第一个请求之前**就压掉了，turn 不靠 400 兜底。"""
    agent, fake, log = await Harness(
        tmp_path,
        [text_stream("摘要正文"), text_stream("好的")],
        context_window_tokens=_SMALL_WINDOW,
    ).build()
    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert result.error is None
    # 两次调用：先摘要，再本轮对话。若走的是 400 → 压缩 → 重试，会是三次且第 0 次是对话。
    assert fake.calls == 2
    assert len(_summary_requests(fake)) == 1
    assert fake.requests[0] is _summary_requests(fake)[0]
    # 发给模型的第一条对话请求里，旧历史已经是摘要——证明压在 build_request 之前。
    conversation = fake.requests[1].messages
    assert conversation[0].role == "system"
    assert "【上下文已压缩】" in conversation[1].text
    # 40 组问答（80 条）被压到远远少于 80 条，且最早的那一组真的不在了：
    # 不是"发出去之后才想起来压"，而是压完才发。
    assert len(conversation) < 2 * _LONG_HISTORY
    assert not any("第 0 个问题" in message.text for message in conversation)
    assert len(_compaction_events(log)) == 1


async def test_summarizer_failure_does_not_block_and_retries_once(tmp_path: Path) -> None:
    """摘要失败：请求照发、turn 不崩，且本 turn 只尝试过一次摘要（steps=2 也不重试）。"""
    agent, fake, log = await Harness(
        tmp_path,
        [
            LlmError("gateway down", code=ErrorCode.LLM_HTTP_ERROR),
            tool_stream([("c1", "list_dir", {"path": "."})]),
            text_stream("好了"),
        ],
        context_window_tokens=_SMALL_WINDOW,
    ).build()
    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    # 三次调用：失败的摘要 → 第一步 → 第二步。第二步即便仍然超窗口也不再试摘要。
    assert fake.calls == 3
    assert len(_summary_requests(fake)) == 1
    # 压不动就照原文发：旧历史一条没少，用户的这句话在请求里。
    assert _compaction_events(log) == []
    assert any(message.text == "继续" for message in fake.requests[1].messages)


# —— C1-B：有效输入预算、边界、压后重估与有限失败 ——


def _small_budget() -> int:
    """4k 窗口、默认输出 2048、自动余量 max(256, 5%×4000)=256 时的有效输入预算。"""
    return _SMALL_WINDOW - 2_048 - 256


async def test_small_window_budget_subtracts_output_reserve_and_margin(
    tmp_path: Path,
) -> None:
    """T03：4000 窗口下有效输入预算 = 4000 − 2048 − 256 = 1696（不是 0.9×窗口）。"""
    agent, _fake, _log = await Harness(
        tmp_path, [text_stream("好的")], context_window_tokens=_SMALL_WINDOW, history=0
    ).build()
    spec = agent._llm.prepare(SELECTION)
    decision = agent._input_budget_decision(spec)

    assert decision.enabled is True
    assert decision.output_reserve == 2_048
    assert decision.safety_margin == 256
    assert decision.input_budget == _small_budget()

    # D9 显式覆盖：max_output_tokens / safety_margin_tokens 非 0 时按配置值扣除。
    agent.rebind(
        config=AgentConfig(
            max_chars=200_000,
            retry=_no_retry(),
            context_window_tokens=_SMALL_WINDOW,
            max_output_tokens=1_000,
            safety_margin_tokens=500,
        )
    )
    overridden = agent._input_budget_decision(spec)
    assert overridden.output_reserve == 1_000
    assert overridden.safety_margin == 500
    assert overridden.input_budget == _SMALL_WINDOW - 1_000 - 500


async def test_presend_gate_uses_exact_budget_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T05：估算恰好等于预算（1696）不压；预算 +1（1697）压一次。"""
    budget = _small_budget()

    def at_budget(self: TokenMeter, messages: object, tools: object = ()) -> int:
        return budget

    monkeypatch.setattr(TokenMeter, "estimate", at_budget)
    agent, fake, log = await Harness(
        tmp_path, [text_stream("好的")], context_window_tokens=_SMALL_WINDOW
    ).build()
    agent.send("继续")
    at_boundary = await agent.run_turn()

    assert at_boundary is not None and at_boundary.reason is TurnEndReason.COMPLETED
    assert fake.calls == 1
    assert _summary_requests(fake) == []
    assert _compaction_events(log) == []

    def over_budget(self: TokenMeter, messages: object, tools: object = ()) -> int:
        return budget + 1

    monkeypatch.setattr(TokenMeter, "estimate", over_budget)
    agent2, fake2, log2 = await Harness(
        tmp_path,
        [text_stream("摘要正文"), text_stream("好的")],
        context_window_tokens=_SMALL_WINDOW,
    ).build()
    agent2.send("继续")
    over = await agent2.run_turn()

    assert over is not None and over.reason is TurnEndReason.COMPLETED
    assert len(_summary_requests(fake2)) == 1
    assert len(_compaction_events(log2)) == 1
    # 摘要 + 本轮对话：压了一次就发出，不是 400 之后的重试路径。
    assert fake2.calls == 2


async def test_compaction_rebuilds_messages_and_reestimates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T06：压后必须重新装配并再次估算；第二次估算严格小于第一次。"""
    estimates: list[int] = []
    original_estimate = TokenMeter.estimate

    def spy_estimate(self: TokenMeter, messages: object, tools: object = ()) -> int:
        value = original_estimate(self, messages, tools)  # type: ignore[arg-type]
        estimates.append(value)
        return value

    message_calls: list[int] = []
    original_messages = Agent._messages

    def spy_messages(self: Agent, spec: object) -> list[object]:
        result = original_messages(self, spec)  # type: ignore[arg-type]
        message_calls.append(len(result))
        return list(result)

    monkeypatch.setattr(TokenMeter, "estimate", spy_estimate)
    monkeypatch.setattr(Agent, "_messages", spy_messages)

    agent, fake, log = await Harness(
        tmp_path,
        [text_stream("摘要正文"), text_stream("好的")],
        context_window_tokens=_SMALL_WINDOW,
    ).build()
    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert len(_compaction_events(log)) == 1
    assert len(_summary_requests(fake)) == 1
    # 压前 `_messages` 一次 + 压后重建一次，共 2 次。
    assert len(message_calls) == 2
    assert len(estimates) == 2
    assert estimates[0] > _small_budget()
    assert estimates[1] < estimates[0]


async def test_still_over_after_compaction_sends_with_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """T07：压后仍超 → 只压 1 次、记 WARNING、照发请求、turn 仍能正常完成（D5）。"""
    budget = _small_budget()

    def still_over(self: TokenMeter, messages: object, tools: object = ()) -> int:
        return budget + 1

    monkeypatch.setattr(TokenMeter, "estimate", still_over)
    caplog.set_level(logging.WARNING)

    agent, fake, log = await Harness(
        tmp_path,
        [text_stream("摘要正文"), text_stream("好的")],
        context_window_tokens=_SMALL_WINDOW,
    ).build()
    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert result.error is None
    # 摘要只压了一次，之后就照发：摘要 + 对话 = 2 次调用。
    assert len(_summary_requests(fake)) == 1
    assert len(_compaction_events(log)) == 1
    assert fake.calls == 2
    assert any("after compaction" in record.getMessage() for record in caplog.records)
