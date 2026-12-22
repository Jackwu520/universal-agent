"""E01：工具压力不压时也要能解释；基线从日志末次压缩重建。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.loop import Agent, AgentConfig
from universal_agent.bootstrap.application import build_default_tools
from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.ids import new_session_id
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.model.retry import RetryPolicy
from universal_agent.model.types import (
    AssistantMessage,
    TextBlock,
    ToolCallBlock,
    ToolResultMessage,
)
from universal_agent.security.permission import PermissionMode, Policy
from universal_agent.session.events import SessionEventType
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore
from universal_agent.tool.execution.local import LocalExecution, Workspace
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import ToolRegistry

SELECTION = ModelSelection(provider="fake", model="test-model")
START = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def _config(**overrides: object) -> AgentConfig:
    base = dict(
        max_chars=500_000,
        retry=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0),
        compact_at=0.6,
        compact_keep=0.1,
        tool_result_compact_chars=50_000,
        context_2_0=True,
    )
    base.update(overrides)
    return AgentConfig(**base)  # type: ignore[arg-type]


def _make_agent(log: SessionLog, tmp_path: Path, script: list[object], config: AgentConfig):
    clock = FrozenClock(start=START)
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
    return agent, fake


async def _build(tmp_path: Path, script: list[object], config: AgentConfig):
    clock = FrozenClock(start=START)
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(store, clock, session_id=new_session_id(), cwd=str(tmp_path))
    agent, fake = _make_agent(log, tmp_path, script, config)
    return agent, fake, log


def _seed_tool_results(log: SessionLog, count: int = 20, repeat: int = 2_500) -> None:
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


def _diagnostics(log: SessionLog, reason: str) -> list[dict]:
    return [
        event.data
        for event in log.events
        if event.type is SessionEventType.CONTEXT_DIAGNOSTIC and event.data.get("reason") == reason
    ]


def _compaction_events(log: SessionLog) -> list:
    return [event for event in log.events if event.type is SessionEventType.COMPACTION]


async def test_below_threshold_logs_why_it_did_not_compact(tmp_path: Path) -> None:
    agent, fake, log = await _build(tmp_path, [], _config(tool_result_compact_chars=200_000))
    _seed_tool_results(log)
    await log.flush(durable=True)

    spec = agent._llm.prepare(agent._selection)
    assert await agent._compact_if_tool_pressure(spec, 1) is False

    events = _diagnostics(log, "tool_result_pressure_idle")
    assert events, "未触发时也必须留下可解释的诊断"
    counts = events[-1]["counts"]
    assert counts["threshold"] == 200_000
    assert counts["baseline"] == 0
    assert counts["tool_result_chars"] > 0
    assert counts["headroom"] == 200_000 - counts["tool_result_chars"]
    assert "skip=below_threshold" in events[-1]["notes"]
    assert fake.calls == 0


async def test_disabled_threshold_logs_explicit_skip(tmp_path: Path) -> None:
    agent, _fake, log = await _build(tmp_path, [], _config(tool_result_compact_chars=0))
    _seed_tool_results(log)
    await log.flush(durable=True)

    spec = agent._llm.prepare(agent._selection)
    assert await agent._compact_if_tool_pressure(spec, 1) is False

    events = _diagnostics(log, "tool_result_pressure_idle")
    assert events and "skip=threshold_disabled" in events[-1]["notes"]


async def test_baseline_rebuilt_from_last_compaction_on_resume(tmp_path: Path) -> None:
    """续接会话：新 Agent 不能把基线归零，否则会立刻重压上次留下的 keep 量。"""
    agent, _fake, log = await _build(tmp_path, [text_stream("摘要正文")], _config())
    _seed_tool_results(log)
    await log.flush(durable=True)

    spec = agent._llm.prepare(agent._selection)
    assert await agent._compact_if_tool_pressure(spec, 1) is True
    assert len(_compaction_events(log)) == 1
    baseline = agent._tr_pressure_baseline
    assert baseline > 0

    # 续接：同一份日志、同一配置重新构造 Agent。
    resumed, resumed_fake = _make_agent(log, tmp_path, [], _config())
    assert resumed._tr_pressure_baseline == baseline

    spec2 = resumed._llm.prepare(resumed._selection)
    assert await resumed._compact_if_tool_pressure(spec2, 1) is False
    assert len(_compaction_events(log)) == 1
    assert resumed_fake.calls == 0


async def test_no_compaction_history_keeps_zero_baseline(tmp_path: Path) -> None:
    _agent, _fake, log = await _build(tmp_path, [], _config())
    _seed_tool_results(log, count=2)
    await log.flush(durable=True)

    resumed, _ = _make_agent(log, tmp_path, [], _config())
    assert resumed._tr_pressure_baseline == 0
