"""工具结果压力压缩：单 turn 内历史折叠的契约测试。

覆盖本轮新增的四件事：
1. 工具结果累积超过压力阈值 → 复用现有 Compactor 集中压一次；
2. 每 turn 最多因压力压一次，且低于阈值不付摘要调用的代价；
3. `threshold_override` 让同一压缩器按独立压力线触发，保留量不随之下调；
4. 压缩摘要的 transcript 带 `[seq=N]` 定位前缀——否则旧结果退出活跃上下文后
   模型失去回查索引，`task_recall` 按 seq 回查时无从下手。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.context.builder.compact import Compactor
from universal_agent.agent.context.session.events import SessionEventType
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
    UserMessage,
)
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.intelligence.routing.retry import RetryPolicy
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


def _no_retry() -> RetryPolicy:
    return RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0)


def _config(**overrides: object) -> AgentConfig:
    base = dict(
        max_chars=500_000,
        retry=_no_retry(),
        compact_at=0.6,
        compact_keep=0.1,
        tool_result_compact_chars=50_000,
    )
    base.update(overrides)
    return AgentConfig(**base)  # type: ignore[arg-type]


async def _build(
    tmp_path: Path, script: list[object], config: AgentConfig
) -> tuple[Agent, FakeLlm, SessionLog]:
    clock = FrozenClock(start=START)
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(
        store, clock, session_id=new_session_id(), cwd=str(tmp_path)
    )
    fake = FakeLlm(script)
    llm = LlmRegistry()
    llm.register(fake, name="fake", make_default=SELECTION)
    execution = LocalExecution(Workspace(tmp_path))
    registry = ToolRegistry()
    registry.extend(build_default_tools(execution))
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=clock)
    agent = Agent(
        log=log,
        llm=llm,
        executor=executor,
        selection=SELECTION,
        clock=clock,
        config=config,
    )
    return agent, fake, log


def _seed_tool_results(log: SessionLog, count: int = 20, repeat: int = 2_500) -> None:
    """塞入 count 组 assistant(tool_call)+tool 结果，每组结果 5000 字符。

    配对写入，避免压缩切出孤儿 tool 结果（那会让请求 400）。
    """
    for index in range(count):
        log.assistant_message(
            AssistantMessage(
                content=[
                    TextBlock(text="查一下"),
                    ToolCallBlock(id=f"c{index}", name="probe", arguments={}),
                ]
            )
        )
        log.tool_result(
            ToolResultMessage(
                tool_call_id=f"c{index}",
                content=[TextBlock(text="日志" * repeat)],
            )
        )


def _compaction_events(log: SessionLog) -> list:
    return [event for event in log.events if event.type is SessionEventType.COMPACTION]


async def test_pressure_triggers_then_resets_baseline(tmp_path: Path) -> None:
    """超压力阈值 → 压一次；基线重置后要**再新增一个阈值**才触发第二次。

    基线制是"避免反复修改旧结果"的关键：压完仍有 keep 量在视野里，若按绝对线
    判断会立刻再压、同一批旧结果被改写多次。
    """
    agent, fake, log = await _build(
        tmp_path, [text_stream("摘要正文"), text_stream("摘要正文2")], _config()
    )
    _seed_tool_results(log)
    await log.flush(durable=True)

    spec = agent._llm.prepare(agent._selection)
    before = agent._tool_result_chars()
    assert before > 50_000
    assert await agent._compact_if_tool_pressure(spec, 1) is True
    assert len(_compaction_events(log)) == 1
    baseline = agent._tr_pressure_baseline
    # 压缩后基线下降（旧结果被折叠）；立即再判不触发，脚本不消耗。
    assert baseline < before
    assert await agent._compact_if_tool_pressure(spec, 1) is False
    assert len(_compaction_events(log)) == 1
    assert fake.calls == 1
    # 再造一个阈值的工具结果 → 再次触发（第二份摘要脚本）。
    _seed_tool_results(log, count=20)
    await log.flush(durable=True)
    assert agent._tool_result_chars() >= baseline + 50_000
    assert await agent._compact_if_tool_pressure(spec, 1) is True
    assert len(_compaction_events(log)) == 2
    assert fake.calls == 2


async def test_below_pressure_does_nothing(tmp_path: Path) -> None:
    """压力未到阈值 → 不触发，且付零次 LLM 调用。"""
    agent, fake, log = await _build(
        tmp_path, [], _config(tool_result_compact_chars=200_000)
    )
    _seed_tool_results(log)  # ~100k < 200k
    await log.flush(durable=True)

    spec = agent._llm.prepare(agent._selection)
    assert await agent._compact_if_tool_pressure(spec, 1) is False
    assert len(_compaction_events(log)) == 0
    assert fake.calls == 0


def test_threshold_override_allows_low_threshold_plan() -> None:
    """全局阈值极高时不压；给低 threshold_override 后同一压缩器能压。"""
    nodes = [
        (index, UserMessage(content=[TextBlock(text=chr(ord("a") + index) * 1_000)]))
        for index in range(4)
    ]
    compactor = Compactor(threshold_chars=10_000_000, keep_chars=1_500)
    assert compactor.plan(nodes) is None  # type: ignore[arg-type]
    plan = compactor.plan(nodes, threshold_override=2_000)  # type: ignore[arg-type]
    assert plan is not None
    assert plan.before_chars > 0
    # 保留量不随覆盖阈值收紧：仍是 keep_chars=1500 口径下的 from-tail 保留。
    assert plan.units >= 2


async def test_compaction_transcript_carries_seq_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """压缩摘要输入里带 `[seq=N]`：旧结果退出活跃上下文后仍可回查。"""
    captured: dict[str, str] = {}
    original = Compactor.summarize

    async def _spy(self: Compactor, plan: object, **kwargs: object) -> object:
        captured["transcript"] = getattr(plan, "transcript", "")
        return await original(self, plan, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Compactor, "summarize", _spy)
    agent, _fake, log = await _build(tmp_path, [text_stream("摘要正文")], _config())
    _seed_tool_results(log)
    await log.flush(durable=True)

    spec = agent._llm.prepare(agent._selection)
    assert await agent._compact_if_tool_pressure(spec, 1) is True
    assert "[seq=" in captured.get("transcript", "")
