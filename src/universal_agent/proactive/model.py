"""Proactive 认知模型客户端：复用 LlmRegistry，受限调用，用量与失败可追溯。

配置规则（TASK-05 §5.7）：

- **默认共享主模型**：未配置独立认知模型时，直接复用主 `LlmRegistry` 的
  `default_selection`；不建立第二套注册体系，也不改变主 Agent 的身份/权限/记忆。
- **允许独立配置**：装配层可按 `UA_PROACTIVE_LLM_*` 构造另一个 `LlmRegistry`
  并注入本客户端（provider 可以与主模型不同），引擎只认这个客户端，不认识具体厂商。
- **隐私边界**：本客户端只持有一个 registry/selection，**没有任何自动回退到主模型
  或云端的路径**。本地模型处理受限数据失败时，调用方只能记录失败并保守决策；
  是否改用云端必须由用户显式重新配置授权。
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from universal_agent.model.fold import fold_chunks
from universal_agent.model.meter import chars_to_tokens
from universal_agent.model.registry import (
    CallSpec,
    LlmRegistry,
    ModelSelection,
)
from universal_agent.model.types import (
    FinishReason,
    LlmRequest,
    Message,
    TextBlock,
    Usage,
    message_text,
)
from universal_agent.proactive.contracts import (
    MODEL_DECISION_KEYS,
    ModelDecisionDraft,
)

_LOCAL_PROVIDER_HINTS = ("local", "ollama", "lmstudio", "llama.cpp", "llamacpp")


def infer_local_provider(provider: str, base_url: str | None = None) -> bool:
    """判断 provider 是否是本地执行（用于隐私回退审计与决策记录）。"""
    name = (provider or "").strip().lower()
    if any(hint in name for hint in _LOCAL_PROVIDER_HINTS):
        return True
    if base_url:
        host = base_url.strip().lower()
        return host.startswith(
            ("http://127.0.0.1", "http://localhost", "http://[::1]", "https://127.0.0.1")
        )
    return False


def estimate_messages_tokens(messages: list[Message]) -> int:
    """按全仓统一口径估算输入 token（含每条消息的固定开销）。"""
    total = 0
    for message in messages:
        total += chars_to_tokens(message_text(message)) + 8
    return total


@dataclass(frozen=True, slots=True)
class ModelCallResult:
    """一次模型请求的结果（成功或失败都记录真实 provider/model/用量）。"""

    ok: bool
    provider: str
    model: str
    local: bool
    text: str = ""
    usage: Usage | None = None
    error: str | None = None


class ProactiveModelClient:
    """受限单次认知请求的模型客户端（无自动云端回退）。"""

    def __init__(
        self,
        registry: LlmRegistry,
        selection: ModelSelection | None = None,
        *,
        local: bool | None = None,
        owns_registry: bool = False,
        use_aux: bool = False,
    ) -> None:
        self._registry = registry
        self._selection = selection
        self._local_override = local
        self._owns_registry = owns_registry
        self._use_aux = use_aux

    @classmethod
    def for_main_registry(cls, registry: LlmRegistry) -> ProactiveModelClient:
        """共享主模型 registry：不复制 registry；辅助任务模型配置了就跟随它，否则默认模型。"""
        return cls(
            registry,
            selection=None,
            local=None,
            owns_registry=False,
            use_aux=True,
        )

    def _current_selection(self) -> ModelSelection:
        if self._selection is not None:
            return self._selection
        if self._use_aux:
            return self._registry.aux_selection
        return self._registry.default_selection

    def _resolve_local(self, selection: ModelSelection) -> bool:
        if self._local_override is not None:
            return self._local_override
        if self._registry.provider_is_local(selection.provider):
            return True
        return infer_local_provider(selection.provider)

    @property
    def provider(self) -> str:
        try:
            return self._current_selection().provider
        except Exception:
            return ""

    @property
    def model(self) -> str:
        try:
            return self._current_selection().model
        except Exception:
            return ""

    @property
    def is_local(self) -> bool:
        try:
            return self._resolve_local(self._current_selection())
        except Exception:
            return bool(self._local_override)

    async def call(
        self,
        messages: list[Message],
        *,
        max_output_tokens: int,
        timeout_s: float | None,
    ) -> ModelCallResult:
        """执行一次模型请求；所有失败都转换成 `ok=False` 的结果，不向上抛。"""
        provider = self.provider
        model = self.model
        local = self.is_local
        try:
            spec = self._registry.prepare(self._selection)
            provider = spec.provider
            model = spec.model
            local = (
                self._local_override
                if self._local_override is not None
                else self._registry.provider_is_local(spec.provider)
                or infer_local_provider(spec.provider)
            )
            adapter = self._registry.adapter_for(spec.provider)
            request = self._build_request(spec, messages, max_output_tokens=max_output_tokens)
        except Exception as exc:
            return ModelCallResult(
                ok=False,
                provider=provider,
                model=model,
                local=local,
                error=f"{type(exc).__name__}: {str(exc)[:200]}",
            )
        chunks = []
        try:
            async with asyncio.timeout(timeout_s if timeout_s and timeout_s > 0 else None):
                async for chunk in adapter.stream(request):
                    chunks.append(chunk)
        except TimeoutError:
            return ModelCallResult(
                ok=False, provider=provider, model=model, local=local, error="timeout"
            )
        except Exception as exc:
            return ModelCallResult(
                ok=False,
                provider=provider,
                model=model,
                local=local,
                error=f"{type(exc).__name__}: {str(exc)[:200]}",
            )
        try:
            folded = fold_chunks(chunks)
        except Exception as exc:
            return ModelCallResult(
                ok=False,
                provider=provider,
                model=model,
                local=local,
                error=f"fold_error: {type(exc).__name__}: {str(exc)[:200]}",
            )
        if folded.finish is FinishReason.ERROR or folded.error is not None:
            detail = folded.error.message if folded.error is not None else "model error"
            code = folded.error.code if folded.error is not None else "error"
            return ModelCallResult(
                ok=False,
                provider=provider,
                model=model,
                local=local,
                usage=folded.usage,
                error=f"model_error: {code}: {str(detail)[:200]}",
            )
        text = folded.message.text.strip()
        if not text:
            return ModelCallResult(
                ok=False,
                provider=provider,
                model=model,
                local=local,
                usage=folded.usage,
                error="empty_response",
            )
        return ModelCallResult(
            ok=True,
            provider=provider,
            model=model,
            local=local,
            text=text,
            usage=folded.usage,
        )

    def _build_request(
        self,
        spec: CallSpec,
        messages: list[Message],
        *,
        max_output_tokens: int,
    ) -> LlmRequest:
        request = self._registry.build_request(
            spec,
            messages,
            # 仅作网关会话黏性路由头（部分网关缺它直接 400）；不是用户会话，
            # 不落盘、不关联 ContextBuilder，每次受限请求独立。
            session_id=f"proactive-{uuid.uuid4().hex}",
        )
        cap = max(16, int(max_output_tokens))
        existing = request.max_tokens
        bounded = min(existing, cap) if existing is not None and existing > 0 else cap
        return request.model_copy(update={"max_tokens": bounded})

    async def aclose(self) -> None:
        if self._owns_registry:
            await self._registry.aclose()


_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)


def parse_model_output(text: str) -> tuple[ModelDecisionDraft | None, str | None]:
    """严格解析模型输出：只接受受限字段的 JSON 对象；任何伪造/非法内容拒绝。

    返回 `(draft, None)` 或 `(None, error)`。
    """
    raw_text = (text or "").strip()
    if not raw_text:
        return None, "empty_output"
    fenced = _FENCE_RE.match(raw_text)
    if fenced:
        raw_text = fenced.group(1).strip()
    try:
        decoded = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"invalid_json: {str(exc)[:120]}"
    if not isinstance(decoded, dict):
        return None, "output_not_object"
    forbidden = sorted(str(key) for key in set(decoded) - MODEL_DECISION_KEYS)
    if forbidden:
        return None, f"forbidden_fields: {', '.join(forbidden)}"
    # 嵌套动作/查询也限制为普通 JSON 结构，拒绝把任意对象塞进候选输出。
    try:
        draft = ModelDecisionDraft.model_validate(decoded)
    except ValidationError as exc:
        first: dict[str, Any] = (
            dict(exc.errors()[0]) if exc.errors() else {"loc": (), "msg": "validation error"}
        )
        loc = ".".join(str(part) for part in first.get("loc", ()))
        return None, f"invalid_output: {loc}: {first.get('msg', 'invalid')}"
    return draft, None


def extract_text_content(message: Any) -> str:
    """把 AssistantMessage 的文本块拼起来（模型候选 JSON 提取用）。"""
    content = getattr(message, "content", ())
    return "".join(block.text for block in content if isinstance(block, TextBlock))


__all__ = [
    "ModelCallResult",
    "ProactiveModelClient",
    "estimate_messages_tokens",
    "extract_text_content",
    "infer_local_provider",
    "parse_model_output",
]
