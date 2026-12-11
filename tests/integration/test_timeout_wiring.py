"""超时的生产接线：`Settings` → `AgentConfig`，以及 env 的解析口径。

守三件事：

1. **接线只有一条，且真的通了。** `Settings.turn_timeout_s` → `AgentConfig.turn_timeout_s`；
   `Settings.llm_request_timeout_s` → `AgentConfig.retry.request_timeout_s`。
   让 `Agent` 自己去读 `Settings` 会让 `agent/runtime` 反向依赖 `platform`
   （`tests/architecture/test_layering.py` 会红），所以这条线必须钉在装配层。
2. **默认关闭。** 不配时两个字段都是 `None`，turn 照常跑完。
3. **非法值不得变成"立刻超时"。** `-1` / `0` / 空串一律归为 `None`（关闭）；
   写坏了（非数字）启动即失败，不猜。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.context.session.events import TurnEndReason
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.exceptions.errors import ConfigError
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        **overrides,
    )


async def _runtime(tmp_path: Path, settings: Settings) -> Runtime:
    registry = LlmRegistry()
    registry.register(FakeLlm([text_stream("好的")]), name="fake", make_default=SELECTION)
    return await Runtime.create(settings, llm=registry)


async def _agent_config(tmp_path: Path, settings: Settings) -> object:
    runtime = await _runtime(tmp_path, settings)
    log = await runtime.new_session(title="timeout-wiring")
    return runtime.agent(log)._config


# —— T7：接线 ——


async def test_settings_turn_timeout_reaches_the_agent_config(tmp_path: Path) -> None:
    """`Settings(turn_timeout_s=30)` → `AgentConfig.turn_timeout_s == 30`。"""
    config = await _agent_config(tmp_path, _settings(tmp_path, turn_timeout_s=30))

    assert config.turn_timeout_s == 30


async def test_settings_request_timeout_reaches_the_retry_policy(tmp_path: Path) -> None:
    """请求级总时限落在 `RetryPolicy` 上，且**不改**其它重试口径。"""
    config = await _agent_config(tmp_path, _settings(tmp_path, llm_request_timeout_s=2.5))

    assert config.retry.request_timeout_s == 2.5
    # 只加时间口径：重试次数与退避保持默认，既有语义一个字没动。
    assert config.retry.max_attempts == 3
    assert config.retry.base_delay == 0.5
    assert config.retry.max_delay == 8.0


async def test_env_values_reach_the_agent_config(tmp_path: Path) -> None:
    """`UA_TURN_TIMEOUT_S` / `UA_LLM_REQUEST_TIMEOUT_S` 走 `load()` 也到得了。"""
    settings = Settings.load(
        workspace=tmp_path,
        env={"UA_TURN_TIMEOUT_S": "0.5", "UA_LLM_REQUEST_TIMEOUT_S": "12"},
    )
    assert settings.turn_timeout_s == 0.5
    assert settings.llm_request_timeout_s == 12

    config = await _agent_config(tmp_path, settings)
    assert config.turn_timeout_s == 0.5
    assert config.retry.request_timeout_s == 12


async def test_default_settings_keep_both_timeouts_off(tmp_path: Path) -> None:
    """默认：两个字段都是 `None`，且 turn 照常跑完（不记 deadline、不进计时分支）。"""
    settings = _settings(tmp_path)
    assert settings.turn_timeout_s is None
    assert settings.llm_request_timeout_s is None

    runtime = await _runtime(tmp_path, settings)
    log: SessionLog = await runtime.new_session(title="timeout-wiring")
    agent = runtime.agent(log)
    assert agent._config.turn_timeout_s is None
    assert agent._config.retry.request_timeout_s is None

    agent.send("在吗")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert agent._turn_deadline is None


# —— T8：非法值 ——


@pytest.mark.parametrize("raw", ["-1", "0", "0.0", "-0.5", ""])
def test_non_positive_or_blank_values_turn_the_timeout_off(
    tmp_path: Path, raw: str
) -> None:
    """`<= 0` 与空串 = 关闭。**不得**表现为"立刻超时"。

    这不是宽容，是防误伤：一次手滑的 `UA_TURN_TIMEOUT_S=0` 若被当成"0 秒上限"，
    后果是所有请求秒失败，而写它的人几乎一定是想"别管它"。
    """
    settings = Settings.load(
        workspace=tmp_path,
        env={"UA_TURN_TIMEOUT_S": raw, "UA_LLM_REQUEST_TIMEOUT_S": raw},
    )

    assert settings.turn_timeout_s is None
    assert settings.llm_request_timeout_s is None


def test_a_garbage_value_fails_the_startup_instead_of_silently_disabling(
    tmp_path: Path,
) -> None:
    """写坏了（`abc`）**启动即失败**。

    静默归成 `None` 的后果是"配了保护但它是关的"，而这在日志里看不出来；
    启动失败至少立刻可见，与 `_size` / `_ratio` 的口径一致。
    """
    with pytest.raises(ConfigError):
        Settings.load(workspace=tmp_path, env={"UA_TURN_TIMEOUT_S": "abc"})
