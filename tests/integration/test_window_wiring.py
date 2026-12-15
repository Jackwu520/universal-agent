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

import logging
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
from universal_agent.agent.intelligence.routing.registry import (
    LlmRegistry,
    ModelCapability,
    ModelSelection,
)
from universal_agent.agent.intelligence.routing.retry import RetryPolicy
from universal_agent.agent.kernel.exceptions.errors import ConfigError
from universal_agent.agent.runtime.agent_loop.loop import AgentConfig
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")

# 小窗口：0.9 × 4000 = 3600 token 一定被越过，而字符口径（默认 max_chars=160_000，
# 阈值 96_000 字符）在这个体量的历史下绝不会触发——"压了没有"只能来自发前检查。
_WINDOW = 4_000
# 40 组问答约 7.2k 个汉字 + 工具 schema。按统一口径汉字 1 字/token 折算加上每条消息的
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


# —— 5. C1-B：token_guard 可观测性、模型切换与切换失败一致性 ——


async def test_declared_window_enables_token_guard_view(tmp_path: Path) -> None:
    """T01：已声明窗口 → settings_view().token_guard 启用并回出有效预算与快照。"""
    settings = _settings(tmp_path, context_window=_WINDOW)
    runtime, fake = await _runtime(
        tmp_path,
        [
            text_stream("摘要正文"),
            text_stream("好的", usage=Usage(input_tokens=1_200, output_tokens=20)),
        ],
        settings,
    )
    log = await _session(runtime)
    agent = runtime.agent(log)
    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert fake.calls == 2
    view = runtime.settings_view()["token_guard"]
    assert view["enabled"] is True
    assert view["context_window"] == _WINDOW
    assert view["source"] == "explicit"
    assert view["output_reserve"] == 2_048
    assert view["effective_input_budget"] == _WINDOW - 2_048 - 256
    # 发前估算真的跑过并留下观测值；provider 回报的真实用量也进了快照。
    assert isinstance(view["last_estimated_input"], int) and view["last_estimated_input"] > 0
    assert view["last_prompt_tokens"] == 1_200
    assert view["context_pressure"] == 0.3


async def test_undeclared_window_reports_disabled_and_logs_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """T02：未声明窗口 → 保护未启用、reason 非空、估算不调用、INFO 只记一条。"""
    caplog.set_level(logging.INFO)
    settings = _settings(tmp_path)
    runtime, fake = await _runtime(
        tmp_path,
        [text_stream("好的"), text_stream("好的")],
        settings,
    )
    log = await _session(runtime)
    agent = runtime.agent(log)

    agent.send("继续")
    first = await agent.run_turn()
    agent.send("再继续")
    second = await agent.run_turn()

    assert first is not None and first.reason is TurnEndReason.COMPLETED
    assert second is not None and second.reason is TurnEndReason.COMPLETED
    assert fake.calls == 2
    view = runtime.settings_view()["token_guard"]
    assert view["enabled"] is False
    assert isinstance(view["reason"], str) and view["reason"]
    assert view["context_window"] is None
    assert view["source"] == "unknown"
    assert view["effective_input_budget"] is None
    assert view["output_reserve"] is None
    assert view["last_estimated_input"] is None
    # 两轮 turn 同一原因只记一条 INFO（不按步/按轮刷屏）。
    inactive = [
        record for record in caplog.records if "token guard inactive" in record.getMessage()
    ]
    assert len(inactive) == 1


async def test_rebind_from_large_to_small_model_compresses_next_turn(tmp_path: Path) -> None:
    """T08：大窗口模型不压；切到小窗口模型后下一 turn 按新窗口触发压缩。"""
    large_window = 32_768
    settings = _settings(tmp_path, context_window=large_window)
    runtime, big_fake = await _runtime(
        tmp_path,
        [text_stream("大模型回答", usage=Usage(input_tokens=8_000, output_tokens=20))],
        settings,
    )
    log = await _session(runtime)
    agent = runtime.agent(log)

    agent.send("继续")
    first = await agent.run_turn()
    assert first is not None and first.reason is TurnEndReason.COMPLETED
    # 7k token 远低于大窗口的有效预算（32768 − 2048 − 1638），一次也不压。
    assert _summary_requests(big_fake) == []
    assert _compaction_events(log) == []

    small_fake = FakeLlm(
        [
            text_stream("摘要正文"),
            text_stream("小模型回答", usage=Usage(input_tokens=3_000, output_tokens=10)),
        ]
    )
    small_llm = LlmRegistry()
    small_llm.register(
        small_fake,
        name="small",
        make_default=ModelSelection(
            provider="small",
            model="small-model",
            capability=ModelCapability(context_window=_WINDOW, source="explicit"),
        ),
    )
    agent.rebind(
        llm=small_llm,
        config=AgentConfig(
            max_chars=settings.max_prompt_chars,
            retry=_no_retry(),
            compact_at=settings.compact_at,
            compact_keep=settings.compact_keep,
            context_window_tokens=_WINDOW,
        ),
    )
    assert agent._meter.snapshot().context_pressure is None

    agent.send("换个模型")
    second = await agent.run_turn()
    assert second is not None and second.reason is TurnEndReason.COMPLETED
    assert len(_summary_requests(small_fake)) == 1
    assert len(_compaction_events(log)) == 1
    assert len(small_fake.requests) == 2
    # 新窗口进了新 meter：3000 / 4000 = 0.75。
    assert agent._meter.snapshot().context_pressure == 0.75


async def test_rebind_from_small_to_large_model_stops_compressing(tmp_path: Path) -> None:
    """T09：小窗口配置切换到声明大窗口的模型后，同一份历史不再触发压缩。"""
    settings = _settings(tmp_path, context_window=_WINDOW)
    runtime, _small_fake = await _runtime(tmp_path, [], settings)
    log = await _session(runtime)
    agent = runtime.agent(log)
    assert agent._config.context_window_tokens == _WINDOW

    large_fake = FakeLlm(
        [text_stream("大模型回答", usage=Usage(input_tokens=8_000, output_tokens=20))]
    )
    large_llm = LlmRegistry()
    large_llm.register(
        large_fake,
        name="large",
        make_default=ModelSelection(
            provider="large",
            model="large-model",
            capability=ModelCapability(context_window=32_768, source="explicit"),
        ),
    )
    agent.rebind(
        llm=large_llm,
        config=AgentConfig(
            max_chars=settings.max_prompt_chars,
            retry=_no_retry(),
            compact_at=settings.compact_at,
            compact_keep=settings.compact_keep,
            context_window_tokens=32_768,
        ),
    )

    agent.send("继续")
    result = await agent.run_turn()
    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert _summary_requests(large_fake) == []
    assert _compaction_events(log) == []
    assert large_fake.calls == 1


async def test_rebind_keeps_session_identity_and_swaps_derived_objects(tmp_path: Path) -> None:
    """T10：常驻 Agent 切换只换 config/llm/meter/compactor；会话身份与日志不变。"""
    settings = _settings(tmp_path)
    runtime, _fake = await _runtime(tmp_path, [], settings)
    log = await _session(runtime, history=0)
    agent = runtime.agent(log)
    session_id = agent.session_id
    old_meter = agent._meter
    old_compactor = agent._compactor

    new_config = AgentConfig(
        max_chars=50_000,
        retry=_no_retry(),
        compact_at=0.6,
        compact_keep=0.35,
        context_window_tokens=_WINDOW,
        max_output_tokens=1_000,
        safety_margin_tokens=500,
    )
    new_fake = FakeLlm([text_stream("好的")])
    new_llm = LlmRegistry()
    new_llm.register(new_fake, name="fake", make_default=SELECTION)
    agent.rebind(config=new_config, llm=new_llm)

    assert agent.session_id == session_id
    assert agent._log is log
    assert str(log.session_id) == session_id
    assert agent._config is new_config
    assert agent._llm is new_llm
    assert agent._meter is not old_meter
    assert agent._compactor is not old_compactor

    agent.send("继续")
    result = await agent.run_turn()
    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert new_fake.calls == 1
    seqs = [event.seq for event in log.events]
    assert seqs == sorted(set(seqs))


async def test_compactor_budget_follows_spec_capability_not_only_config(tmp_path: Path) -> None:
    """P3-04：压缩器摘要预算与 `_summary_budget_decision(spec)` 同源。

    场景：`AgentConfig.context_window_tokens=0`（未配置窗口），但模型注册的
    `ModelSelection.capability` 声明了 `context_window=4_000`。发前闸门按
    `spec.capability` 启用；旧实现 `_compactor` 仍按 config=0 构造（无
    `input_token_budget`，摘要输入上限 `transcript_chars=40_000` 字符），与闸门
    口径分叉。现在 `_maybe_compact` 按 `_effective_capability(spec)` 现造压缩器，
    摘要请求的 transcript 与 max_tokens 都被 4k 窗口夹住。
    """
    settings = _settings(tmp_path)  # context_window=0
    selection = ModelSelection(
        provider="fake",
        model="capped-model",
        capability=ModelCapability(context_window=_WINDOW, source="explicit"),
    )
    fake = FakeLlm([text_stream("摘要正文"), text_stream("好的")])  # type: ignore[arg-type]
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=selection)
    runtime = await Runtime.create(settings, llm=registry)
    log = await _session(runtime)
    agent = runtime.agent(log)
    assert agent._config.context_window_tokens == 0

    agent.send("继续")
    result = await agent.run_turn()
    assert result is not None and result.reason is TurnEndReason.COMPLETED

    summaries = _summary_requests(fake)
    assert len(summaries) == 1
    summary_request = summaries[0]
    # 摘要预算 = 4000 − 3072 − max(256, 200) = 672 token（与 config 无关）。
    assert summary_request.max_tokens == 672
    # transcript 按全中文保守折算被夹到 ≤ 672 字符：整段 prompt 远小于未夹取的 40k 字符。
    assert len(summary_request.messages[0].text) < 2_000
    assert len(_compaction_events(log)) == 1


async def test_reload_llm_failure_keeps_old_llm_and_settings(tmp_path: Path) -> None:
    """T19：切换失败（provider 装不上 / 预算字段非法）不得留下混合态。"""
    settings = _settings(tmp_path)
    runtime, _fake = await _runtime(tmp_path, [], settings)
    old_llm = runtime.llm
    old_settings = runtime.settings
    valid = {
        "UA_LLM_BASE_URL": "https://example.com/v1",
        "UA_LLM_API_KEY": "k",
        "UA_LLM_MODEL": "m",
        "UA_LLM_CONTEXT_WINDOW": "4k",
    }

    with pytest.raises(ConfigError):
        runtime.reload_llm({"UA_LLM_MODEL": "m"})
    assert runtime.llm is old_llm
    assert runtime.settings is old_settings

    # provider 能装上、预算字段非法：必须先构造全部成功再一次性赋值。
    with pytest.raises(ConfigError, match="UA_MAX_PROMPT_CHARS"):
        runtime.reload_llm({**valid, "UA_MAX_PROMPT_CHARS": "not-a-number"})
    assert runtime.llm is old_llm
    assert runtime.settings is old_settings

    runtime.reload_llm(valid)
    assert runtime.llm is not old_llm
    assert runtime.settings.context_window == _WINDOW
    # 只重算模型预算相关字段，工作区与权限等不被波及。
    assert runtime.settings.workspace == old_settings.workspace
    assert runtime.settings.permission == old_settings.permission


async def test_assistant_events_record_request_model_and_provider_across_rebind(
    tmp_path: Path,
) -> None:
    """P3-08：每条 assistant 事件记录实际请求的 model/provider；切模型后记录新值。"""
    settings = _settings(tmp_path)
    runtime, _first_fake = await _runtime(
        tmp_path, [text_stream("第一答", usage=Usage(input_tokens=100, output_tokens=5))], settings
    )
    log = await _session(runtime, history=0)
    agent = runtime.agent(log)
    agent.send("一")
    await agent.run_turn()

    second_fake = FakeLlm([text_stream("第二答", usage=Usage(input_tokens=120, output_tokens=6))])
    second_llm = LlmRegistry()
    second_llm.register(
        second_fake,
        name="other",
        make_default=ModelSelection(provider="other", model="other-model"),
    )
    agent.rebind(llm=second_llm)
    agent.send("二")
    await agent.run_turn()

    assistant_events = [
        event for event in log.events if event.type is SessionEventType.ASSISTANT_MESSAGE
    ]
    assert len(assistant_events) == 2
    assert assistant_events[0].data["model"] == SELECTION.model
    assert assistant_events[0].data["provider"] == SELECTION.provider
    assert assistant_events[1].data["model"] == "other-model"
    assert assistant_events[1].data["provider"] == "other"
