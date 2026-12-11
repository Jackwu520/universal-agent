"""Provider 注册与模型路由。

Agent Core 只认 `ModelSelection`（provider + model + params），不认厂商。
换模型 = 改配置；换协议 = 注册另一个 adapter。Core 一行不改。

`prepare()` 产出 `CallSpec`（**冻结的调用代**）：一个 turn 内即使 UI 切了模型，
正在跑的 step 也必须用同一代配置，否则中途换模型会让工具 schema 与思维链对不上。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx
from pydantic import Field, SecretStr

from universal_agent.agent.intelligence.contracts.adapter import LlmAdapter
from universal_agent.agent.intelligence.contracts.types import (
    LlmRequest,
    Message,
    StrictModel,
    ToolSchema,
)
from universal_agent.agent.intelligence.providers.openai_compat import (
    OpenAiCompatAdapter,
    OpenAiCompatConfig,
)
from universal_agent.agent.kernel.exceptions.errors import ConfigError


class ModelSelection(StrictModel):
    provider: str
    model: str
    params: dict[str, Any] = Field(default_factory=dict)


class CallSpec(StrictModel):
    provider: str
    model: str
    params: dict[str, Any] = Field(default_factory=dict)
    generation: int = 0


class LlmRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, LlmAdapter] = {}
        self._default: ModelSelection | None = None
        self._generation = 0

    # —— 注册 ——

    def register(
        self,
        adapter: LlmAdapter,
        *,
        name: str | None = None,
        make_default: ModelSelection | None = None,
    ) -> None:
        """`name` 是**部署名**（如 `opencode-go`），默认取协议名（如 `openai_compat`）。

        两者必须分开：同一个 `openai_compat` 适配器可以被装配成多个网关实例，
        session 里记录的应该是用户认识的那个名字，而不是协议名。
        """
        key = name or adapter.name
        if key in self._adapters:
            raise ValueError(f"adapter already registered: {key}")
        self._adapters[key] = adapter
        if make_default is not None:
            self._default = make_default

    def set_default(self, selection: ModelSelection) -> None:
        self._default = selection

    @property
    def default_selection(self) -> ModelSelection:
        if self._default is None:
            raise ConfigError("no default model selection configured")
        return self._default

    def adapter_for(self, provider: str) -> LlmAdapter:
        adapter = self._adapters.get(provider)
        if adapter is None:
            raise ConfigError(f"unknown llm provider: {provider}")
        return adapter

    # —— 调用代 ——

    def prepare(self, selection: ModelSelection | None = None) -> CallSpec:
        chosen = selection or self.default_selection
        self._generation += 1
        return CallSpec(
            provider=chosen.provider,
            model=chosen.model,
            params=dict(chosen.params),
            generation=self._generation,
        )

    def build_request(
        self,
        spec: CallSpec,
        messages: list[Message],
        tools: list[ToolSchema] | None = None,
        *,
        session_id: str | None = None,
    ) -> LlmRequest:
        params = spec.params
        return LlmRequest(
            model=spec.model,
            messages=messages,
            tools=tools or [],
            temperature=params.get("temperature"),
            max_tokens=params.get("max_tokens"),
            tool_choice=params.get("tool_choice"),
            session_id=session_id,
        )

    async def aclose(self) -> None:
        for adapter in self._adapters.values():
            aclose = getattr(adapter, "aclose", None)
            if aclose is not None:
                await aclose()

    # —— 装配 ——

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str],
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> LlmRegistry:
        """从环境变量装配一个 OpenAI-compatible provider。

        缺 key/base_url/model 一律 `ConfigError`，**不静默用默认值**：
        连错网关比启动失败更难排查。
        """
        missing = [
            name
            for name in ("UA_LLM_BASE_URL", "UA_LLM_API_KEY", "UA_LLM_MODEL")
            if not env.get(name)
        ]
        if missing:
            raise ConfigError(f"missing llm env: {', '.join(missing)}")

        provider = env.get("UA_LLM_PROVIDER") or "openai_compat"
        reasoning_effort = (env.get("UA_LLM_REASONING_EFFORT") or "").strip()
        config = OpenAiCompatConfig(
            base_url=env["UA_LLM_BASE_URL"],
            api_key=SecretStr(env["UA_LLM_API_KEY"]),
            usage_schema="anthropic" if env.get("UA_LLM_USAGE_SCHEMA") == "anthropic" else "openai",
            timeout=float(env.get("UA_LLM_TIMEOUT") or 120),
            session_header=env.get("UA_LLM_SESSION_HEADER") or None,
            # 默认不发这个字段：云端网关会 400 拒绝不认识的字段。本地 Ollama 的 /v1 只认
            # `reasoning_effort`（`think: false` 与 `/no_think` 都被忽略），不关思考的话
            # qwen3.5:9b 会把 max_tokens 全花在思维链上、正文为空。
            extra_body={"reasoning_effort": reasoning_effort} if reasoning_effort else {},
        )
        registry = cls()
        registry.register(
            OpenAiCompatAdapter(config, transport=transport),
            name=provider,
            make_default=ModelSelection(
                provider=provider,
                model=env["UA_LLM_MODEL"],
                params=_params_from_env(env),
            ),
        )
        return registry


def _params_from_env(env: Mapping[str, str]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if env.get("UA_LLM_MAX_TOKENS"):
        params["max_tokens"] = int(env["UA_LLM_MAX_TOKENS"])
    if env.get("UA_LLM_TEMPERATURE"):
        params["temperature"] = float(env["UA_LLM_TEMPERATURE"])
    return params
