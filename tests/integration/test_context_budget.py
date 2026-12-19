"""上下文预算档位与超限自愈的契约测试。

四件会静默坏掉的事：

1. **档位被悄悄夹回去**：用户写 `600k` 却仍按 `160k` 跑，日志里只有一个数字，
   没有任何"被夹了"的痕迹——而用户以为预算已经调大；
2. **夹取方向反了**：拿字符数去比 token 数还能比反，结果是预算比模型窗口还大，
   第一次长会话就 400；
3. **把参数错误当成超限**：每次请求写错都白压一次历史，上下文越压越短，越短越笨；
4. **压完不重试 / 无限重试**：前者等于没做，后者每轮多花一次摘要调用还卡死。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.context.builder.compact import Compactor
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.context.session.surface import fold_surface
from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    TextBlock,
    UserMessage,
)
from universal_agent.agent.intelligence.providers.openai_compat import http_error, is_overflow
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.intelligence.routing.retry import RetryPolicy
from universal_agent.agent.kernel.exceptions.errors import ConfigError, ErrorCode, LlmError
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.runtime.agent_loop.loop import Agent, AgentConfig
from universal_agent.extensions.capabilities.tools.definitions import build_default_tools
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.configuration.config import Settings
from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace
from universal_agent.security.policy.permission import PermissionMode, Policy

SELECTION = ModelSelection(provider="fake", model="test-model")


def _settings(tmp_path: Path, **env: str) -> Settings:
    return Settings.load(workspace=tmp_path, env=dict(env))


# —— 档位解析 ——


def test_budget_accepts_short_units(tmp_path: Path) -> None:
    assert _settings(tmp_path, UA_MAX_PROMPT_CHARS="300k").max_prompt_chars == 300_000
    assert _settings(tmp_path, UA_MAX_PROMPT_CHARS="0.6m").max_prompt_chars == 600_000
    assert _settings(tmp_path, UA_MAX_PROMPT_CHARS="450000").max_prompt_chars == 450_000


def test_budget_rejects_nonsense(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        _settings(tmp_path, UA_MAX_PROMPT_CHARS="大一点")
    # 0 与负数不是"用默认值"，是配置写错了：静默回落会让用户以为改生效了。
    with pytest.raises(ConfigError):
        _settings(tmp_path, UA_MAX_PROMPT_CHARS="0")


def test_output_reserve_and_safety_margin_settings(tmp_path: Path) -> None:
    """C1-B/M19：输出预留与安全余量可从环境解析，缺省为 0（走默认口径）。"""
    defaults = _settings(tmp_path)
    assert defaults.max_output_tokens == 0
    assert defaults.safety_margin_tokens == 0

    configured = _settings(
        tmp_path,
        UA_LLM_CONTEXT_WINDOW="32k",
        UA_LLM_MAX_OUTPUT_TOKENS="4k",
        UA_LLM_SAFETY_MARGIN_TOKENS="512",
    )
    assert configured.context_window == 32_000
    assert configured.max_output_tokens == 4_000
    assert configured.safety_margin_tokens == 512

    with pytest.raises(ConfigError, match="UA_LLM_SAFETY_MARGIN_TOKENS"):
        _settings(tmp_path, UA_LLM_SAFETY_MARGIN_TOKENS="auto")


# —— 窗口夹取 ——


def test_budget_clamped_by_declared_window(tmp_path: Path) -> None:
    """C1-C/M18 行为变更 + P2-05：按 token 换算夹取，且按中文 1 字/token 保守折回。

    旧实现 `min(600k, 200k) = 200_000`（1 字符 = 1 token）；现在先扣输出预留
    2048 与余量 max(256, 5%×200k)=10_000，可用 187_952 token；折回字符时按
    全中文最坏情况（`tokens_to_chars` = 1 字/token）得 187_952（若乘 2.5 会得到
    469_880，全中文场景实际 token 数会超出 200k 窗口约 2.5 倍）。
    """
    settings = _settings(tmp_path, UA_MAX_PROMPT_CHARS="600k", UA_LLM_CONTEXT_WINDOW="200k")
    assert settings.max_prompt_chars == 187_952
    assert settings.context_window == 200_000


def test_budget_unclamped_without_window(tmp_path: Path) -> None:
    """没声明窗口就不夹：这是个显式的选择，不是遗漏。"""
    settings = _settings(tmp_path, UA_MAX_PROMPT_CHARS="600k")
    assert settings.max_prompt_chars == 600_000
    assert settings.context_window == 0


def test_window_does_not_raise_a_small_budget(tmp_path: Path) -> None:
    settings = _settings(tmp_path, UA_MAX_PROMPT_CHARS="100k", UA_LLM_CONTEXT_WINDOW="600k")
    assert settings.max_prompt_chars == 100_000


def test_clamp_uses_token_conversion_and_reserves(tmp_path: Path) -> None:
    """T21：window=32768 → (32768 − 2048 − 1638) = 29_082 token，按全中文 1 字/token
    折回 → 29_082 字符（P2-05）。

    旧实现只给 32_768 字符（≈13k token），六成窗口被白白浪费；新实现按
    `tokens_to_chars`（保守按全中文）折回字符，并且夹取只往下、不往上抬用户预算。
    """
    settings = _settings(tmp_path, UA_MAX_PROMPT_CHARS="600k", UA_LLM_CONTEXT_WINDOW="32768")
    assert settings.max_prompt_chars == 29_082
    # 用户预算本身低于可用换算值时维持原样。
    small = _settings(tmp_path, UA_MAX_PROMPT_CHARS="10k", UA_LLM_CONTEXT_WINDOW="32768")
    assert small.max_prompt_chars == 10_000


def test_clamp_at_small_window_boundary(tmp_path: Path) -> None:
    """T22：window=4000 → 输出 2048 + 余量 256，可用 1696 token → 1696 字符（全中文）。"""
    settings = _settings(tmp_path, UA_MAX_PROMPT_CHARS="600k", UA_LLM_CONTEXT_WINDOW="4000")
    assert settings.max_prompt_chars == 1_696

    configured = _settings(
        tmp_path,
        UA_MAX_PROMPT_CHARS="600k",
        UA_LLM_CONTEXT_WINDOW="4000",
        UA_LLM_MAX_OUTPUT_TOKENS="1000",
        UA_LLM_SAFETY_MARGIN_TOKENS="500",
    )
    # 可用 = 4000 − 1000 − 500 = 2500 token；全中文保守折算仍是 1 字/token。
    assert configured.max_prompt_chars == 2_500


def test_clamp_keeps_zero_window_unchanged(tmp_path: Path) -> None:
    """T23：window=0 时夹取逐字沿用旧行为（不扣预留、不换算）。"""
    settings = _settings(
        tmp_path,
        UA_MAX_PROMPT_CHARS="600k",
        UA_LLM_MAX_OUTPUT_TOKENS="4k",
        UA_LLM_SAFETY_MARGIN_TOKENS="512",
    )
    assert settings.context_window == 0
    assert settings.max_prompt_chars == 600_000


def test_clamp_raises_when_reserve_consumes_window(tmp_path: Path) -> None:
    """T24/P3-03：输出预留吃满窗口 → 配置加载直接抛 ConfigError，不再静默返回 0。

    静默 0 的后果：`max_prompt_chars=0` 裁光历史，token 闸门又因无可用预算
    `enabled=False`，用户完全看不出配置已经不可用。
    """
    # 默认输出预留 2048 + 余量 256 已经超过 2k 窗口本身。
    with pytest.raises(ConfigError, match="UA_LLM_CONTEXT_WINDOW"):
        _settings(tmp_path, UA_MAX_PROMPT_CHARS="600k", UA_LLM_CONTEXT_WINDOW="2k")

    with pytest.raises(ConfigError, match="UA_LLM_CONTEXT_WINDOW"):
        _settings(
            tmp_path,
            UA_MAX_PROMPT_CHARS="600k",
            UA_LLM_CONTEXT_WINDOW="2k",
            UA_LLM_MAX_OUTPUT_TOKENS="1900",
        )

    # 热更新路径同一口径：refresh_model_budget 也不能把窗口夹成不可用的 0。
    from universal_agent.platform.configuration.config import refresh_model_budget

    base = _settings(tmp_path)
    with pytest.raises(ConfigError, match="UA_LLM_CONTEXT_WINDOW"):
        refresh_model_budget(base, {"UA_LLM_CONTEXT_WINDOW": "2k"})


def test_refresh_budget_keeps_existing_budget_when_env_omits_it(tmp_path: Path) -> None:
    """P3-03：只改模型/窗口的局部更新缺少 UA_MAX_PROMPT_CHARS 时不得重置预算为默认值。"""
    from universal_agent.platform.configuration.config import refresh_model_budget

    base = _settings(tmp_path, UA_MAX_PROMPT_CHARS="40k")
    assert base.max_prompt_chars == 40_000

    # 只给窗口，不给 UA_MAX_PROMPT_CHARS：预算应保持 40_000（仍受新窗口夹取下限）。
    updated = refresh_model_budget(base, {"UA_LLM_CONTEXT_WINDOW": "200k"})
    assert updated.max_prompt_chars == 40_000

    # 窗口夹到比现有预算更小时仍向下夹，不往上抬。
    small = refresh_model_budget(base, {"UA_LLM_CONTEXT_WINDOW": "4k"})
    assert small.max_prompt_chars == 1_696


# —— 压缩比例 ——


def test_compaction_ratios_follow_env(tmp_path: Path) -> None:
    settings = _settings(tmp_path, UA_COMPACT_AT="0.72", UA_COMPACT_KEEP="0.45")
    assert settings.compact_at == 0.72
    assert settings.compact_keep == 0.45


def test_keep_above_at_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        _settings(tmp_path, UA_COMPACT_AT="0.5", UA_COMPACT_KEEP="0.6")


# —— 超限识别 ——


def test_overflow_recognized_from_body() -> None:
    error = http_error(
        400,
        '{"error":{"message":"This model\'s maximum context length is 65536 tokens"}}',
    )
    assert error.code == ErrorCode.CONTEXT_OVERFLOW
    # 原样重发一定还超，所以它不是可重试错误。
    assert error.retryable is False


def test_plain_bad_request_is_not_overflow() -> None:
    error = http_error(400, '{"error":{"message":"invalid tool_call_id c9"}}')
    assert error.code == ErrorCode.LLM_HTTP_ERROR


def test_hint_helper_matches_overflow_only() -> None:
    assert is_overflow(400, "prompt is too long: 300000 tokens > 200000")
    assert not is_overflow(500, "context length")
    assert not is_overflow(400, "missing field 'model'")


# —— 强制压缩 ——


def _filler(count: int, size: int = 200) -> list[tuple[int, UserMessage]]:
    return [
        (index, UserMessage(content=[TextBlock(text=f"{index}:" + "背景" * size)]))
        for index in range(count)
    ]


def test_force_plan_ignores_threshold() -> None:
    compactor = Compactor(threshold_chars=10_000_000, keep_chars=9_000_000)
    nodes = _filler(8)

    assert compactor.plan(nodes) is None
    forced = compactor.plan(nodes, force=True)
    assert forced is not None
    # 强制时必须真的腾出空间：保留量收到一半，不能压完还没变短。
    assert forced.before_chars > 0
    assert forced.units >= 2


def test_force_plan_still_needs_enough_units() -> None:
    """只有两组消息时没有可折叠区间，硬压只会切出一个空洞。"""
    compactor = Compactor(threshold_chars=10, keep_chars=5)
    assert compactor.plan(_filler(2), force=True) is None


# —— 端到端：400 之后压缩并重试 ——


class _Harness:
    def __init__(
        self,
        tmp_path: Path,
        script: list[object],
        *,
        history: int = 6,
        context_window_tokens: int = 0,
    ) -> None:
        self.tmp_path = tmp_path
        self.script = script
        self.history = history
        self.context_window_tokens = context_window_tokens

    async def build(self) -> tuple[Agent, FakeLlm, SessionLog]:
        clock = FrozenClock()
        store = JsonlStore(self.tmp_path / "sessions")
        log = await SessionLog.create(
            store, clock, session_id=new_session_id(), cwd=str(self.tmp_path)
        )
        for index in range(self.history):
            log.user_message(f"第 {index} 个问题：" + "背景说明" * 20)
            log.assistant_message(
                AssistantMessage(content=[TextBlock(text=f"第 {index} 个回答：" + "细节" * 40)])
            )
        await log.flush(durable=True)

        fake = FakeLlm(self.script)
        llm = LlmRegistry()
        llm.register(fake, name="fake", make_default=SELECTION)

        execution = LocalExecution(Workspace(self.tmp_path))
        registry = ToolRegistry()
        registry.extend(build_default_tools(execution))
        executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=clock)

        agent = Agent(
            log=log,
            llm=llm,
            executor=executor,
            selection=SELECTION,
            clock=clock,
            # 预算故意设得极大：本用例要证明的是"上游说装不下"时本地估算让位，
            # 而不是"估算超了所以压缩"。
            config=AgentConfig(
                max_chars=10_000_000,
                retry=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0),
                compact_at=0.6,
                compact_keep=0.35,
                context_window_tokens=self.context_window_tokens,
            ),
        )
        return agent, fake, log


def _overflow() -> LlmError:
    return LlmError(
        "context window exceeded",
        code=ErrorCode.CONTEXT_OVERFLOW,
        details={"status": 400},
    )


async def test_overflow_compacts_and_retries(tmp_path: Path) -> None:
    harness = _Harness(
        tmp_path,
        [_overflow(), text_stream("摘要正文"), text_stream("好的")],
    )
    agent, fake, log = await harness.build()

    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    # 三次调用：超限的那次 → 摘要 → 重试。
    assert fake.calls == 3
    assert "对话记录" in fake.requests[1].messages[0].text

    events = [e for e in log.events if e.type is SessionEventType.COMPACTION]
    assert len(events) == 1

    # 重试看到的确实是压缩后的历史，而不是原样再发一遍。
    first, retried = fake.requests[0].messages, fake.requests[2].messages
    assert len(fold_surface(log.events)) < len(first) + 1
    assert "【上下文已压缩】" in retried[1].text


async def test_overflow_degrades_only_once(tmp_path: Path) -> None:
    """压完还是超就认输：无限降级会让用户端表现为卡死，而账单一直在涨。"""
    harness = _Harness(
        tmp_path,
        [_overflow(), text_stream("摘要正文"), _overflow()],
    )
    agent, fake, _log = await harness.build()

    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.ERROR
    assert result.error is not None
    assert result.error["code"] == ErrorCode.CONTEXT_OVERFLOW
    assert fake.calls == 3


async def test_presend_plus_overflow_compaction_is_bounded(tmp_path: Path) -> None:
    """T15：发前压一次 + 400 兜底压一次，本 turn 摘要调用合计 ≤ 2 次。"""
    harness = _Harness(
        tmp_path,
        [text_stream("摘要一"), _overflow(), text_stream("摘要二"), text_stream("好的")],
        history=40,
        context_window_tokens=4_000,
    )
    agent, fake, log = await harness.build()

    agent.send("继续")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    summaries = [request for request in fake.requests if "对话记录" in request.messages[0].text]
    assert len(summaries) == 2
    events = [event for event in log.events if event.type is SessionEventType.COMPACTION]
    assert len(events) == 2
    # 摘要一 → 被 400 打回的对话 → 摘要二 → 重试成功的对话。
    assert fake.calls == 4


def test_workspace_allowlist_parses_semicolon_separated_paths(tmp_path: Path) -> None:
    """UA_WORKSPACES 用 os.pathsep 分隔：Windows 路径含冒号，不能用冒号切。"""
    from universal_agent.platform.configuration.config import Settings

    first = tmp_path / "one"
    second = tmp_path / "two"
    first.mkdir()
    second.mkdir()
    env = {
        "UA_DATA_DIR": str(tmp_path / "data"),
        "UA_WORKSPACES": os.pathsep.join([str(first), str(second), str(first)]),
    }
    settings = Settings.load(workspace=tmp_path, dotenv=False, env=env)
    assert settings.workspaces == (first.resolve(), second.resolve())


def test_imbalanced_output_reserve_warns_before_requests_fail(tmp_path: Path, caplog) -> None:
    """P1-3：还没吃满窗口但比例失衡时提前告警，字段指向明确。"""
    with caplog.at_level(
        logging.WARNING, logger="universal_agent.platform.configuration.config"
    ):
        settings = _settings(
            tmp_path,
            UA_LLM_CONTEXT_WINDOW="8k",
            UA_LLM_MAX_OUTPUT_TOKENS="5k",
        )
    assert settings.context_window == 8_000
    assert any("配置一致性告警" in record.message for record in caplog.records)
    assert any("UA_LLM_MAX_OUTPUT_TOKENS" in record.message for record in caplog.records)
