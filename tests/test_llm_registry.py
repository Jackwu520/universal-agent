"""Registry 测试：部署名与协议名分离、缺配置必须炸、调用代递增。"""

from __future__ import annotations

import httpx
import pytest
from pydantic import SecretStr

from universal_agent.kernel.errors import ConfigError
from universal_agent.llm.openai_compat import OpenAiCompatAdapter, OpenAiCompatConfig
from universal_agent.llm.registry import LlmRegistry, ModelSelection
from universal_agent.llm.types import user_text

ENV = {
    "UA_LLM_BASE_URL": "https://gateway.test/v1",
    "UA_LLM_API_KEY": "sk-test",
    "UA_LLM_MODEL": "deepseek-v4.1-flash",
    "UA_LLM_PROVIDER": "opencode-go",
    "UA_LLM_SESSION_HEADER": "X-Session-Id",
    "UA_LLM_USAGE_SCHEMA": "openai",
    "UA_LLM_MAX_TOKENS": "2048",
}


def test_deployment_name_is_separate_from_protocol_name() -> None:
    registry = LlmRegistry.from_env(ENV)
    spec = registry.prepare()

    assert spec.provider == "opencode-go"
    assert spec.model == "deepseek-v4.1-flash"
    assert spec.params["max_tokens"] == 2048
    assert isinstance(registry.adapter_for("opencode-go"), OpenAiCompatAdapter)


def test_missing_env_raises_config_error() -> None:
    with pytest.raises(ConfigError, match="UA_LLM_API_KEY"):
        LlmRegistry.from_env({"UA_LLM_BASE_URL": "x", "UA_LLM_MODEL": "y"})


def test_generation_increments_so_steps_can_freeze_config() -> None:
    registry = LlmRegistry()
    registry.register(
        OpenAiCompatAdapter(
            OpenAiCompatConfig(base_url="https://x/v1", api_key=SecretStr("k")),
            transport=httpx.MockTransport(lambda _: httpx.Response(200)),
        ),
        name="gw",
        make_default=ModelSelection(provider="gw", model="m1"),
    )

    first = registry.prepare()
    second = registry.prepare(ModelSelection(provider="gw", model="m2"))

    assert second.generation > first.generation
    assert first.model == "m1"
    request = registry.build_request(second, [user_text("hi")], session_id="s1")
    assert request.model == "m2"
    assert request.session_id == "s1"
