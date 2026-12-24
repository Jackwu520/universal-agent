"""Provider 注册与模型路由。

Agent Core 只认 `ModelSelection`（provider + model + params），不认厂商。
换模型 = 改配置；换协议 = 注册另一个 adapter。Core 一行不改。

`prepare()` 产出 `CallSpec`（**冻结的调用代**）：一个 turn 内即使 UI 切了模型，
正在跑的 step 也必须用同一代配置，否则中途换模型会让工具 schema 与思维链对不上。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Mapping
from typing import Any, Literal

import httpx
from pydantic import Field, SecretStr

from universal_agent.kernel.errors import ConfigError
from universal_agent.model.adapter import (
    ConcurrencyLimitedAdapter,
    LlmAdapter,
    LlmConcurrency,
)
from universal_agent.model.catalog import ModelCatalog, ModelProfile
from universal_agent.model.fold import fold_chunks
from universal_agent.model.openai_compat import (
    OpenAiCompatAdapter,
    OpenAiCompatConfig,
)
from universal_agent.model.types import (
    LlmRequest,
    Message,
    StrictModel,
    ToolSchema,
    message_text,
    user_text,
)

# 能力来源的优先级：explicit（用户显式配置）> declared（provider 声明，本轮不实现，
# 只留位次）> unknown（未知，必须显式降级，不许静默当"有保护"）。
CapabilitySource = Literal["explicit", "declared", "unknown"]


class ModelCapability(StrictModel):
    """当前部署实例的能力。**不是**厂商宣传的理论上限。

    `qwen3.5:4b` 一类本地模型在 `GET /v1/models` 里报 262144，那是模型加载配置的上限，
    不是当前部署实例的有效窗口；把理论值当有效窗口会直接制造 400。所以这里的未知态
    用 `None` 而不是 0——0 与"未知"必须在类型上就能区分（未知要降级并告警）。
    """

    context_window: int | None = None
    # 模型**自身**的输出上限，None = 未知。输出预留不得超过它（C1-3 第 4 点）。
    max_output_tokens: int | None = None
    # 输入输出是否共享同一个窗口（多数 chat 模型）；独立计量的网关见
    # `effective_input_budget` 里的未验证分支。
    output_shares_window: bool = True
    # 推理 token 是否计入输出配额，None = 未知（保守按"计入"处理，见 C2 实测）。
    reasoning_in_output: bool | None = None
    # 当前模型是否接受图片输入。None = 未知（按"未开启"处理，不猜）。
    # 事实源是模型档案的 `images`（`UA_LLM_IMAGES`）：`read_image` 等媒体工具据此
    # 在调用时 fail-closed——把图发给不支持视觉的模型只会换来 400 或白花 token。
    image_input: bool | None = None
    source: CapabilitySource = "unknown"
    note: str = ""


class BudgetDecision(StrictModel):
    """一次请求的输入预算判定。纯数据，无行为；`enabled=False` 时 `reason` 必须非空。"""

    enabled: bool
    input_budget: int = 0
    output_reserve: int = 0
    safety_margin: int = 0
    reason: str = "ok"


class ModelSelection(StrictModel):
    provider: str
    model: str
    params: dict[str, Any] = Field(default_factory=dict)
    capability: ModelCapability | None = None


class CallSpec(StrictModel):
    provider: str
    model: str
    params: dict[str, Any] = Field(default_factory=dict)
    generation: int = 0
    # 冻结到整个 turn：同一个 turn 内即使 UI 切了模型，能力也不能中途换。
    capability: ModelCapability | None = None


class LlmRegistry:
    def __init__(self, concurrency: LlmConcurrency | None = None) -> None:
        self._adapters: dict[str, LlmAdapter] = {}
        self._capabilities: dict[str, ModelCapability] = {}
        self._default: ModelSelection | None = None
        self._generation = 0
        # C5（D11）：Runtime 级共享额度。默认不限制；装配层从 Settings 注入上限。
        self._concurrency = concurrency or LlmConcurrency()
        self._limited_adapters: dict[str, ConcurrencyLimitedAdapter] = {}
        # 多模型档案（`models.json`）：按档案 id 记住选择与是否本地（隐私审计用）。
        self._selections: dict[str, ModelSelection] = {}
        self._local_providers: dict[str, bool] = {}
        self._aux: ModelSelection | None = None

    # —— 注册 ——

    def register(
        self,
        adapter: LlmAdapter,
        *,
        name: str | None = None,
        make_default: ModelSelection | None = None,
        local: bool = False,
    ) -> None:
        """`name` 是**部署名**（如 `opencode-go`），默认取协议名（如 `openai_compat`）。

        两者必须分开：同一个 `openai_compat` 适配器可以被装配成多个网关实例，
        session 里记录的应该是用户认识的那个名字，而不是协议名。
        `local` 标记该部署是否本地（回环地址），供主动认知的隐私审计沿用。
        """
        key = name or adapter.name
        if key in self._adapters:
            raise ValueError(f"adapter already registered: {key}")
        self._adapters[key] = adapter
        self._local_providers[key] = local
        if make_default is not None:
            self._default = make_default
            self._selections[key] = make_default
            if make_default.capability is not None:
                self._capabilities[key] = make_default.capability

    def selection_for_profile(self, profile_id: str) -> ModelSelection | None:
        """档案 id → `ModelSelection`；不存在返回 None（调用方回落到默认模型）。"""
        return self._selections.get(profile_id)

    def provider_is_local(self, provider: str) -> bool:
        """注册时标记的本地部署（回环 Base URL）。未登记的按非本地处理。"""
        return self._local_providers.get(provider, False)

    def set_aux_selection(self, selection: ModelSelection | None) -> None:
        """辅助任务模型（主动认知/后台提炼等）；None = 跟随默认模型。"""
        self._aux = selection

    @property
    def aux_selection(self) -> ModelSelection:
        if self._aux is not None:
            return self._aux
        return self.default_selection

    def set_trace_store(self, store: Any | None) -> None:
        """把旁路追踪器注入所有支持它的适配器；关闭时传 None 即完全静默。"""
        for adapter in self._adapters.values():
            if hasattr(adapter, "_trace_store"):
                adapter._trace_store = store

    def set_default(self, selection: ModelSelection) -> None:
        self._default = selection
        self._selections.setdefault(selection.provider, selection)
        if selection.capability is not None:
            self._capabilities[selection.provider] = selection.capability

    @property
    def default_selection(self) -> ModelSelection:
        if self._default is None:
            raise ConfigError("no default model selection configured")
        return self._default

    # —— 模型请求并发额度（C5 / D11）——

    @property
    def concurrency(self) -> LlmConcurrency:
        """Runtime 级共享额度对象；`reload_llm()` 把它转交给新 registry。"""
        return self._concurrency

    def set_max_parallel(self, max_parallel: int | None) -> None:
        """装配期从 Settings 注入上限；0 / None = 不限制。"""
        self._concurrency.set_max_parallel(max_parallel)
        self._limited_adapters.clear()

    def attach_concurrency(self, limiter: LlmConcurrency) -> None:
        """复用已有的共享额度对象（reload 后主链与常驻主动链仍共用一把闸门）。"""
        self._concurrency = limiter
        self._limited_adapters.clear()

    def concurrency_snapshot(self) -> dict[str, int | float]:
        """排队/在途/耗时快照，供诊断；不改变任何公开返回类型。"""
        return self._concurrency.snapshot()

    def adapter_for(self, provider: str) -> LlmAdapter:
        adapter = self._adapters.get(provider)
        if adapter is None:
            raise ConfigError(f"unknown llm provider: {provider}")
        if not self._concurrency.limited:
            # 0 = 不限制：返回原适配器，保持既有身份/行为完全不变。
            return adapter
        wrapped = self._limited_adapters.get(provider)
        if wrapped is None:
            wrapped = ConcurrencyLimitedAdapter(adapter, self._concurrency)
            self._limited_adapters[provider] = wrapped
        return wrapped

    def capability_for(self, provider: str) -> ModelCapability:
        """按 3.2 的优先级解析 provider 的能力。

        本轮只有两级落地：`explicit`（注册时给的 env/选择）与 `unknown`（没有任何
        声明）。`declared` 只保留枚举值与位次——从 `GET /v1/models` 探测不是本轮范围，
        而且那里报的是模型加载配置的上限，不是部署实例的有效窗口。
        """
        explicit = self._capabilities.get(provider)
        if explicit is not None:
            return explicit
        default = self._default
        if default is not None and default.provider == provider and default.capability is not None:
            return default.capability
        return ModelCapability(note=f"no capability declared for provider={provider}")

    # —— 调用代 ——

    def prepare(self, selection: ModelSelection | None = None) -> CallSpec:
        chosen = selection or self.default_selection
        self._generation += 1
        capability = (
            chosen.capability
            if chosen.capability is not None
            else self.capability_for(chosen.provider)
        )
        return CallSpec(
            provider=chosen.provider,
            model=chosen.model,
            params=dict(chosen.params),
            generation=self._generation,
            capability=capability,
        )

    def build_request(
        self,
        spec: CallSpec,
        messages: list[Message],
        tools: list[ToolSchema] | None = None,
        *,
        session_id: str | None = None,
        trace_context: Any | None = None,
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
            trace_context=trace_context,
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
                capability=_capability_from_env(env),
            ),
            local=_url_is_local(env["UA_LLM_BASE_URL"]),
        )
        return registry

    @classmethod
    def from_catalog(
        cls,
        catalog: ModelCatalog,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> LlmRegistry:
        """按 `models.json` 装配**全部**模型档案。

        注册键 = 档案 id（`m_xxx`），因此两份指向同一网关的档案互不覆盖；会话里
        `model_id` 直接映射到档案选择。缺默认档案（空表）必须 `ConfigError`，
        不允许留下一个没有默认选择的 registry。
        """
        if not catalog.models:
            raise ConfigError("model catalog has no models")
        default = catalog.default_profile()
        if default is None:  # pragma: no cover - 上面已挡空表
            raise ConfigError("model catalog has no default model")
        registry = cls()
        for profile in catalog.models:
            selection = _selection_from_profile(profile)
            registry.register(
                OpenAiCompatAdapter(_config_from_profile(profile), transport=transport),
                name=profile.id,
                make_default=selection if profile.id == default.id else None,
                local=_url_is_local(profile.base_url),
            )
            registry._selections[profile.id] = selection
        registry._default = registry._selections[default.id]
        aux = catalog.aux_profile()
        if aux is not None:
            registry._aux = registry._selections[aux.id]
        return registry


def _url_is_local(base_url: str) -> bool:
    host = (base_url or "").strip().lower()
    return host.startswith(
        ("http://127.0.0.1", "http://localhost", "http://[::1]", "https://127.0.0.1")
    )


def _config_from_profile(profile: ModelProfile) -> OpenAiCompatConfig:
    return OpenAiCompatConfig(
        base_url=profile.base_url,
        api_key=SecretStr(profile.api_key),
        usage_schema="anthropic" if profile.usage_schema == "anthropic" else "openai",
        timeout=profile.timeout,
        session_header=profile.session_header or None,
        extra_body={"reasoning_effort": profile.reasoning_effort}
        if profile.reasoning_effort
        else {},
    )


def _capability_from_profile(profile: ModelProfile) -> ModelCapability:
    if profile.context_window <= 0 and profile.max_output_tokens <= 0:
        return ModelCapability(
            reasoning_in_output=profile.reasoning_in_output,
            # 窗口与输出没声明（source 仍是 unknown），但「能不能看图」是档案里
            # 显式勾选的布尔事实，必须一并带过去，否则 read_image 会一直判成未知。
            image_input=profile.images,
            note=f"no explicit capability in model profile {profile.id}",
        )
    return ModelCapability(
        context_window=profile.context_window or None,
        max_output_tokens=profile.max_output_tokens or None,
        reasoning_in_output=profile.reasoning_in_output,
        image_input=profile.images,
        source="explicit",
        note=f"from model profile {profile.id}",
    )


def _selection_from_profile(profile: ModelProfile) -> ModelSelection:
    params: dict[str, Any] = {"max_tokens": profile.max_tokens}
    if profile.temperature is not None:
        params["temperature"] = profile.temperature
    return ModelSelection(
        provider=profile.id,
        model=profile.model,
        params=params,
        capability=_capability_from_profile(profile),
    )


_SIZE_UNIT = {"k": 1_000, "m": 1_000_000}


def _positive_size(raw: str, *, name: str) -> int:
    """`4k` / `0.5m` / `32768` → 正整数；写坏了直接 `ConfigError`，不猜。"""
    text = raw.strip().lower().replace("_", "").replace(",", "")
    scale = 1
    if text and text[-1] in _SIZE_UNIT:
        scale = _SIZE_UNIT[text[-1]]
        text = text[:-1]
    try:
        value = float(text)
    except ValueError as exc:
        raise ConfigError(f"invalid {name}={raw!r}; expected e.g. 4k / 0.5m / 32768") from exc
    if value <= 0:
        raise ConfigError(f"invalid {name}={raw!r}; must be positive")
    return int(value * scale)


def _capability_from_env(env: Mapping[str, str]) -> ModelCapability:
    """从 `UA_LLM_*` 读显式能力声明。缺省即 `unknown`，不静默给默认窗口。"""
    window_raw = (env.get("UA_LLM_CONTEXT_WINDOW") or "").strip()
    output_raw = (env.get("UA_LLM_MAX_OUTPUT_TOKENS") or "").strip()
    reasoning_raw = (env.get("UA_LLM_REASONING_IN_OUTPUT") or "").strip().lower()
    images_raw = (env.get("UA_LLM_IMAGES") or "").strip().lower()

    window = _positive_size(window_raw, name="UA_LLM_CONTEXT_WINDOW") if window_raw else None
    max_output = _positive_size(output_raw, name="UA_LLM_MAX_OUTPUT_TOKENS") if output_raw else None
    reasoning: bool | None = None
    if reasoning_raw:
        if reasoning_raw in {"1", "true", "yes", "on"}:
            reasoning = True
        elif reasoning_raw in {"0", "false", "no", "off"}:
            reasoning = False
        else:
            raise ConfigError(
                f"invalid UA_LLM_REASONING_IN_OUTPUT={reasoning_raw!r}; expected true/false"
            )
    image_input: bool | None = None
    if images_raw:
        if images_raw in {"1", "true", "yes", "on"}:
            image_input = True
        elif images_raw in {"0", "false", "no", "off"}:
            image_input = False
        else:
            raise ConfigError(f"invalid UA_LLM_IMAGES={images_raw!r}; expected true/false")

    if window is None and max_output is None and reasoning is None and image_input is None:
        return ModelCapability(note="no explicit capability env")
    return ModelCapability(
        context_window=window,
        max_output_tokens=max_output,
        reasoning_in_output=reasoning,
        image_input=image_input,
        source="explicit",
        note="from UA_LLM_* env",
    )


def _params_from_env(env: Mapping[str, str]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if env.get("UA_LLM_MAX_TOKENS"):
        params["max_tokens"] = int(env["UA_LLM_MAX_TOKENS"])
    if env.get("UA_LLM_TEMPERATURE"):
        params["temperature"] = float(env["UA_LLM_TEMPERATURE"])
    return params


async def probe_profile(
    profile: ModelProfile,
    *,
    request_timeout: float = 20.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """对一条模型档案发一次最小补全请求测试连接。

    只回 `ok` / `latency_ms` / `reply`（截断）或 `error`（截断且抹掉密钥），
    不建第二套注册体系、不改运行时状态；调用方（设置页「测试连接」）自己决定
    失败怎么展示。`transport` 只给测试注入假网关，生产不传。
    """
    timeout = max(1.0, min(profile.timeout, request_timeout))
    started = time.perf_counter()
    adapter = OpenAiCompatAdapter(
        _config_from_profile(profile).model_copy(update={"timeout": timeout}),
        transport=transport,
    )

    def _elapsed_ms() -> int:
        return int((time.perf_counter() - started) * 1000)

    try:
        registry = LlmRegistry()
        registry.register(
            adapter,
            name=profile.id,
            make_default=_selection_from_profile(profile),
            local=_url_is_local(profile.base_url),
        )
        spec = registry.prepare()
        request = registry.build_request(spec, [user_text("ping")]).model_copy(
            update={"max_tokens": min(profile.max_tokens, 16), "tools": []}
        )
        chunks = []
        async with asyncio.timeout(timeout):
            async for chunk in adapter.stream(request):
                chunks.append(chunk)
        folded = fold_chunks(chunks)
        return {
            "ok": True,
            "latency_ms": _elapsed_ms(),
            "model": profile.model,
            "reply": message_text(folded.message)[:80],
        }
    except Exception as exc:
        detail = f"{type(exc).__name__}: {str(exc)[:200]}"
        if profile.api_key:
            detail = detail.replace(profile.api_key, "***")
        return {
            "ok": False,
            "latency_ms": _elapsed_ms(),
            "model": profile.model,
            "error": detail,
        }
    finally:
        with contextlib.suppress(Exception):
            await adapter.aclose()
