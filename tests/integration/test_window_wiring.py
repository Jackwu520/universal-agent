"""生产装配链上的 token 窗口：`Settings.context_window` → `AgentConfig` → `TokenMeter`。

TASK-004 把"发前估算 + 提前压缩"做进了 `Agent`，但 `_turn_deps()` 造配置时不传
`context_window_tokens`，于是这个功能在真实启动里**不可达**：只有测试自己手搓
`AgentConfig` 才能打开。本文件守四件会静默坏掉的事：

1. **接线**：环境/配置里写了窗口，Agent 真的按它判断（不是"配了但没生效"）；
2. **默认关闭**：没声明窗口时 `estimate` 一次都不调用、一条压缩事件都不产生；
3. **rebind 真的换了 meter**：常驻 Agent 从 0 改成 4000 后，**后续** turn 才出现
   发前压缩——若 meter 沿用旧窗口，配置写着 4000、行为却是关的，日志里查不出来；
4. **rebind 不劣化**：换配置时 `max_chars` / `compactor` / `context` 与 meter 一起换，
   不能只换一半（只换 meter 会让字符裁剪仍按旧预算跑）。

构造方式刻意用 `Settings(...)` 直连 Runtime，而不是 `Settings.load`：`load` 会把
`max_prompt_chars` 夹到窗口以内（`_clamp_budget`），4000 的窗口意味着 2400 字符就触发
**字符**压缩，两套阈值会撞在一起，"压了没有"就分不清是谁干的。`Settings.load` 那条
路径单独用一个不跑 turn 的用例验证端口到端口一致。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.intelligence.contracts.meter import TokenMeter
from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    TextBlock,
    Usage,
    user_text,
)
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.intelligence.routing.retry import RetryPolicy
from universal_agent.agent.runtime.agent_loop.loop import AgentConfig
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")

# 小窗口：0.9 × 4000 = 3600 token 一定被越过，而字符口径（默认 max_chars=160_000，
# 阈值 96_000 字符）在这个体量的历史下绝不会触发——"压了没有"只能来自发前检查。
_WINDOW = 4_000
# 40 组问答约 7.2k 字符 + 工具 schema。按 `_CHARS_PER_TOKEN=2.5` 折算加上每条消息的
# 固定开销，估算已远超 3600。
_HISTORY = 40


def _settings(tmp_path: Path, *, context_window: int | None = None) -> Settings:
    data = tmp_path / ".ua"
    extra = {} if context_window is None else {"context_window": context_window}
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        **extra,
    )


def _no_retry() -> RetryPolicy:
    return RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0)


async def _runtime(
    tmp_path: Path, script: list[object], settings: Settings
) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script)  # type: ignore[arg-type]
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    return await Runtime.create(settings, llm=registry), fake


async def _session(runtime: Runtime, *, history: int = _HISTORY) -> SessionLog:
    log = await runtime.new_session(title="window-wiring")
    for index in range(history):
        log.user_message(f"第 {index} 个问题：" + "背景说明" * 20)
        log.assistant_message(
            AssistantMessage(content=[TextBlock(text=f"第 {index} 个回答：" + "细节" * 40)])
        )
    await log.flush(durable=True)
    return log


def _compaction_events(log: SessionLog) -> list:
    return [event for event in log.events if event.type is SessionEventType.COMPACTION]


def _summary_requests(fake: FakeLlm) -> list:
    """摘要请求的特征：prompt 里带"对话记录"（见 `Compactor.SUMMARY_PROMPT`）。"""
    return [request for request in fake.requests if "对话记录" in request.messages[0].text]


# —— 1. 接线 ——


async def test_settings_window_reaches_the_agent_config(tmp_path: Path) -> None:
    """`Settings(context_window=4000)` 造出的 Agent：字段是 4000，且**行为**按 4000 生效。"""
    settings = _settings(tmp_path, context_window=_WINDOW)
    runtime, fake = await _runtime(
        tmp_path, [text_stream("摘要正文"), text_stream("好的")], settings
    )
    log = await _session(runtime)
    agent = runtime.agent(log)

    assert agent._config.context_window_tokens == _WINDOW
    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert result.error is None
    # 两次调用：先摘要，再本轮对话。若走 400 → 压缩 → 重试会是三次且第 0 次是对话。
    assert len(_summary_requests(fake)) == 1
    assert fake.requests[0] is _summary_requests(fake)[0]
    assert len(_compaction_events(log)) == 1


async def test_env_window_setting_reaches_the_agent_config(tmp_path: Path) -> None:
    """`UA_LLM_CONTEXT_WINDOW` 也走同一条线：load → Settings → AgentConfig → meter。

    不跑 turn：这条路径下 `max_prompt_chars` 会被 `_clamp_budget` 夹到窗口以内，
    字符压缩与 token 压缩会同时具备触发条件，行为断言分不清是谁压的。这里只钉
    "配置系统的入口没有半路丢掉这个值"。
    """
    settings = Settings.load(workspace=tmp_path, env={"UA_LLM_CONTEXT_WINDOW": "4k"})
    assert settings.context_window == _WINDOW

    runtime, _fake = await _runtime(tmp_path, [text_stream("好的")], settings)
    log = await _session(runtime, history=0)
    agent = runtime.agent(log)

    assert agent._config.context_window_tokens == _WINDOW


# —— 2. 默认关闭 ——


async def test_default_settings_keeps_presend_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没声明窗口：`estimate` 一次都不调用、零压缩事件、一次对话调用。

    "不压缩"可能是压了没效果，所以这里同时钉住"估算根本没被调用"——默认路径要
    零成本，而不是算完再丢掉。
    """
    calls: list[int] = []
    original = TokenMeter.estimate

    def spy(self: TokenMeter, messages: object, tools: object = ()) -> int:
        calls.append(1)
        return original(self, messages, tools)  # type: ignore[arg-type]

    monkeypatch.setattr(TokenMeter, "estimate", spy)

    settings = _settings(tmp_path)
    assert settings.context_window == 0
    runtime, fake = await _runtime(tmp_path, [text_stream("好的")], settings)
    log = await _session(runtime)
    agent = runtime.agent(log)

    assert agent._config.context_window_tokens == 0
    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert calls == []
    assert _compaction_events(log) == []
    assert fake.calls == 1


# —— 3. rebind 真的换了窗口 ——


async def test_rebind_switches_the_window_for_following_turns(tmp_path: Path) -> None:
    """0 → 4000：第一个 turn 不压，rebind 之后的 turn 才压。证明 meter 换了窗口。"""
    settings = _settings(tmp_path)  # 默认 0
    runtime, fake = await _runtime(
        tmp_path,
        [
            text_stream("第一个回答", usage=Usage(input_tokens=1_000, output_tokens=10)),
            text_stream("摘要正文"),
            text_stream("好的", usage=Usage(input_tokens=3_000, output_tokens=30)),
        ],
        settings,
    )
    log = await _session(runtime)
    agent = runtime.agent(log)

    agent.send("继续")
    first = await agent.run_turn()
    assert first is not None and first.reason is TurnEndReason.COMPLETED
    # 窗口为 0：不估算、不压缩，一次调用就结束。
    assert _summary_requests(fake) == []
    assert _compaction_events(log) == []
    # 窗口为 None 时 `_pressure` 返回 None：这是"meter 手里没有窗口"的可观察证据。
    assert agent._meter.snapshot().calls == 1
    assert agent._meter.snapshot().context_pressure is None

    agent.rebind(
        config=AgentConfig(
            max_chars=settings.max_prompt_chars,
            retry=_no_retry(),
            compact_at=settings.compact_at,
            compact_keep=settings.compact_keep,
            context_window_tokens=_WINDOW,
        )
    )
    # 已知取舍：meter 被重建，累计量随这一轮重新累计。这里如实钉住，避免"以后
    # 有人以为它还在"。
    assert agent._meter.snapshot().calls == 0

    agent.send("再来")
    second = await agent.run_turn()
    assert second is not None and second.reason is TurnEndReason.COMPLETED
    # 发前压缩出现了：脚本第 2 段（摘要）被取用，第 3 段是本轮对话。
    assert len(_summary_requests(fake)) == 1
    assert len(_compaction_events(log)) == 1
    # 新窗口真的进了 meter：有窗口时压力才有数值（本轮 3000 / 4000 = 0.75）；
    # 若 meter 仍拿着旧窗口（None），这里会是 None。
    assert agent._meter.snapshot().context_pressure == 0.75


# —— 4. rebind 不劣化：派生对象一起换 ——


async def test_rebind_updates_derived_objects_together(tmp_path: Path) -> None:
    """换配置时 `max_chars` / `compactor` / `context` / `meter` 必须一起换。"""
    settings = _settings(tmp_path)  # 窗口 0、max_chars=160_000
    runtime, _fake = await _runtime(tmp_path, [text_stream("好的")], settings)
    log = await _session(runtime, history=0)
    agent = runtime.agent(log)

    assert agent._config.max_chars == settings.max_prompt_chars
    old_compactor = agent._compactor
    assert old_compactor is not None
    assert old_compactor.threshold_chars == int(settings.max_prompt_chars * settings.compact_at)
    agent._meter.record(Usage(input_tokens=1_000))
    assert agent._meter.snapshot().context_pressure is None

    new_config = AgentConfig(
        max_chars=50_000,
        retry=_no_retry(),
        compact_at=0.6,
        compact_keep=0.35,
        context_window_tokens=_WINDOW,
    )
    agent.rebind(config=new_config)

    assert agent._config is new_config
    assert agent._config.max_chars == 50_000
    # 压缩器按新预算重建（30_000 = 50_000 × 0.6），不是沿用旧阈值 96_000。
    assert agent._compactor is not None
    assert agent._compactor is not old_compactor
    assert agent._compactor.threshold_chars == 30_000
    # 字符裁剪的预算也跟着走。
    assert agent._context.max_chars == 50_000
    # meter 也换了：同一份 usage 现在能算出压力（1000/4000），旧 meter 会返回 None。
    agent._meter.record(Usage(input_tokens=1_000))
    assert agent._meter.snapshot().context_pressure == 0.25


async def test_rebind_resets_the_calibration_anchor(tmp_path: Path) -> None:
    """T20：rebind 重建 meter 后旧模型的真实 prompt 锚点被清掉，不得成为新窗口的地板。"""
    settings = _settings(tmp_path)
    runtime, _fake = await _runtime(
        tmp_path,
        [text_stream("好的", usage=Usage(input_tokens=120_000, output_tokens=10))],
        settings,
    )
    log = await _session(runtime, history=0)
    agent = runtime.agent(log)

    agent.send("继续")
    result = await agent.run_turn()
    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert agent._meter.snapshot().last_prompt_tokens == 120_000

    agent.rebind(
        config=AgentConfig(
            max_chars=settings.max_prompt_chars,
            retry=_no_retry(),
            compact_at=settings.compact_at,
            compact_keep=settings.compact_keep,
            context_window_tokens=_WINDOW,
        )
    )

    assert agent._meter.snapshot().last_prompt_tokens == 0
    assert agent._meter.estimate([user_text("好")]) < 120_000
