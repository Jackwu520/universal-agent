"""Registry 测试：部署名与协议名分离、缺配置必须炸、调用代递增。"""

from __future__ import annotations

import json

import httpx
import pytest
from pydantic import SecretStr

from universal_agent.agent.intelligence.contracts.types import user_text
from universal_agent.agent.intelligence.providers.openai_compat import (
    OpenAiCompatAdapter,
    OpenAiCompatConfig,
)
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.exceptions.errors import ConfigError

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


_SSE_DONE = (
    b'data: {"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]}\n\n'
    b"data: [DONE]\n\n"
)


async def _sent_payload(env: dict[str, str]) -> dict:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_SSE_DONE
        )

    registry = LlmRegistry.from_env(env, transport=httpx.MockTransport(handler))
    spec = registry.prepare()
    request = registry.build_request(spec, [user_text("hi")])
    async for _ in registry.adapter_for(spec.provider).stream(request):
        pass
    return seen[0]


async def test_reasoning_effort_is_sent_only_when_configured() -> None:
    """本地 Ollama 的 /v1 只认 `reasoning_effort`；云端网关会 400 拒绝不认识的字段。"""
    with_effort = await _sent_payload({**ENV, "UA_LLM_REASONING_EFFORT": "none"})
    assert with_effort["reasoning_effort"] == "none"

    without = await _sent_payload(ENV)
    assert "reasoning_effort" not in without
