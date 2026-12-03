"""OpenAI `/chat/completions` 兼容适配器（SSE）。

覆盖：DeepSeek、Qwen、Ollama、vLLM、OpenRouter、各类自建网关。
一个适配器吃掉 90% 场景，是刻意的取舍（`DECISIONS.md` D-006）：Anthropic 原生协议变体太多，
在还没有第二个真实需求前做它，只会得到一份没人验证过的代码。

三个必须处理的现实差异：

- **usage 口径**：OpenAI 的 `prompt_tokens` 含缓存命中，Anthropic 风格不含。用 `usage_schema` 切。
- **会话黏性头**：部分网关强制要求（本项目网关缺了直接 400），所以 `session_header` 可配置，
  值来自 `LlmRequest.session_id`。
- **tool_call 增量**：`function.arguments` 是字符串切片，必须按 index 拼装，不能每片都解析。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from typing import Any, Literal

import httpx
from pydantic import Field, SecretStr

from universal_agent.kernel.cancel import CancelToken
from universal_agent.kernel.errors import ErrorCode, LlmError
from universal_agent.llm.adapter import LlmAdapter
from universal_agent.llm.types import (
    AssistantMessage,
    BlockEnd,
    BlockStart,
    DeveloperMessage,
    FinishChunk,
    FinishReason,
    ImageBlock,
    LlmErrorInfo,
    LlmRequest,
    Message,
    ReasoningDelta,
    StreamChunk,
    StrictModel,
    SystemMessage,
    TextBlock,
    TextDelta,
    ToolCallDelta,
    ToolSchema,
    Usage,
    UsageChunk,
    UserMessage,
)

# 我们自己分配块下标：推理 0、正文 1、工具 n+2。provider 不提供稳定下标，
# 固定槽位让折叠器不必猜顺序，也让 UI 能稳定地区分"思考"与"回答"。
_REASONING_INDEX = 0
_TEXT_INDEX = 1
_TOOL_BASE_INDEX = 2


class OpenAiCompatConfig(StrictModel):
    base_url: str
    api_key: SecretStr
    usage_schema: Literal["openai", "anthropic"] = "openai"
    headers: dict[str, str] = Field(default_factory=dict)
    timeout: float = 120.0
    include_usage: bool = True
    session_header: str | None = None
    extra_body: dict[str, Any] = Field(default_factory=dict)


class OpenAiCompatAdapter:
    name = "openai_compat"

    def __init__(
        self,
        config: OpenAiCompatConfig,
        *,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(transport=transport, timeout=config.timeout)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # —— 请求 ——

    def _headers(self, request: LlmRequest) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._config.api_key.get_secret_value()}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            **self._config.headers,
        }
        if self._config.session_header and request.session_id:
            headers[self._config.session_header] = request.session_id
        return headers

    def _payload(self, request: LlmRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": to_openai_messages(request.messages),
            "stream": True,
            **self._config.extra_body,
        }
        if self._config.include_usage:
            payload["stream_options"] = {"include_usage": True}
        if request.tools:
            payload["tools"] = to_openai_tools(request.tools)
        if request.tool_choice is not None:
            payload["tool_choice"] = request.tool_choice
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.max_tokens is not None:
            payload["max_tokens"] = request.max_tokens
        return payload

    # —— 流 ——

    async def stream(
        self, request: LlmRequest, *, cancel: CancelToken | None = None
    ) -> AsyncIterator[StreamChunk]:
        if cancel is not None:
            cancel.raise_if_cancelled()

        url = self._config.base_url.rstrip("/") + "/chat/completions"
        try:
            async with self._client.stream(
                "POST",
                url,
                json=self._payload(request),
                headers=self._headers(request),
                timeout=httpx.Timeout(self._config.timeout, connect=10.0),
            ) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "replace")
                    raise http_error(response.status_code, body)
                async for chunk in self._parse(response, cancel):
                    yield chunk
        except httpx.TimeoutException as exc:
            raise LlmError(
                "llm request timed out", code=ErrorCode.LLM_TIMEOUT, retryable=True
            ) from exc
        except httpx.HTTPError as exc:
            raise LlmError(
                f"llm transport error: {exc}", code=ErrorCode.LLM_HTTP_ERROR, retryable=True
            ) from exc

    async def _parse(
        self, response: httpx.Response, cancel: CancelToken | None
    ) -> AsyncIterator[StreamChunk]:
        started: set[int] = set()
        finished: FinishReason | None = None

        async for raw in _iter_sse(response):
            if cancel is not None:
                cancel.raise_if_cancelled()
            if raw == "[DONE]":
                break
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise LlmError(
                    f"invalid SSE payload: {raw[:200]}", code=ErrorCode.LLM_BAD_RESPONSE
                ) from exc

            if payload.get("error"):
                error = payload["error"]
                raise LlmError(
                    str(error.get("message", "provider error")),
                    code=ErrorCode.LLM_HTTP_ERROR,
                    details={"provider_error": error},
                )

            if usage_raw := payload.get("usage"):
                yield UsageChunk(usage=to_usage(usage_raw, self._config.usage_schema))

            choices = payload.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            delta = choice.get("delta") or {}

            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if reasoning:
                if _REASONING_INDEX not in started:
                    started.add(_REASONING_INDEX)
                    yield BlockStart(index=_REASONING_INDEX, kind="reasoning")
                yield ReasoningDelta(index=_REASONING_INDEX, text=str(reasoning))

            content = delta.get("content")
            if content:
                if _TEXT_INDEX not in started:
                    started.add(_TEXT_INDEX)
                    yield BlockStart(index=_TEXT_INDEX, kind="text")
                yield TextDelta(index=_TEXT_INDEX, text=str(content))

            for call in delta.get("tool_calls") or []:
                index = _TOOL_BASE_INDEX + int(call.get("index", 0))
                if index not in started:
                    started.add(index)
                    yield BlockStart(index=index, kind="tool_call")
                function = call.get("function") or {}
                yield ToolCallDelta(
                    index=index,
                    id=call.get("id"),
                    name=function.get("name"),
                    arguments_delta=str(function.get("arguments") or ""),
                )

            finish_reason = choice.get("finish_reason")
            if finish_reason:
                finished = map_finish_reason(str(finish_reason))

        for index in sorted(started):
            yield BlockEnd(index=index)

        if finished is None:
            # 流结束但没有 finish_reason：可能是网关截断。交给折叠器判为 error → 可重试。
            yield FinishChunk(
                reason=FinishReason.ERROR,
                error=LlmErrorInfo(
                    code=str(ErrorCode.LLM_BAD_RESPONSE),
                    message="stream ended without finish_reason",
                ),
            )
            return

        # 没有 usage 不代表出错：部分网关不支持 include_usage。不编造数字，也不报错。
        yield FinishChunk(reason=finished)


async def _iter_sse(response: httpx.Response) -> AsyncIterator[str]:
    """按 SSE 规范拼装 `data:` 行。

    单独处理 `data:` 多行拼接与注释行（`: keep-alive`）：直接把每个 data 行当 JSON 解析，
    会在网关发心跳注释时炸掉。
    """
    buffer: list[str] = []
    async for line in response.aiter_lines():
        if line == "":
            if buffer:
                yield "\n".join(buffer)
                buffer.clear()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            buffer.append(line[5:].lstrip())
        # event: / id: / retry: 对我们无意义，忽略。
    if buffer:
        yield "\n".join(buffer)


def map_finish_reason(reason: str) -> FinishReason:
    mapping = {
        "stop": FinishReason.STOP,
        "tool_calls": FinishReason.TOOL_CALLS,
        "function_call": FinishReason.TOOL_CALLS,
        "length": FinishReason.MAX_TOKENS,
        "content_filter": FinishReason.ERROR,
    }
    return mapping.get(reason, FinishReason.ERROR)


def http_error(status: int, body: str) -> LlmError:
    detail = body[:500]
    if status in (401, 403):
        return LlmError(
            f"llm auth failed ({status})",
            code=ErrorCode.LLM_AUTH,
            retryable=False,
            details={"status": status, "body": detail},
        )
    if status == 429:
        return LlmError(
            "llm rate limited",
            code=ErrorCode.LLM_RATE_LIMITED,
            retryable=True,
            details={"status": status, "body": detail},
        )
    return LlmError(
        f"llm http error ({status})",
        code=ErrorCode.LLM_HTTP_ERROR,
        retryable=status >= 500,
        details={"status": status, "body": detail},
    )


def to_usage(raw: Mapping[str, Any], schema: str) -> Usage:
    prompt = int(raw.get("prompt_tokens") or raw.get("input_tokens") or 0)
    output = int(raw.get("completion_tokens") or raw.get("output_tokens") or 0)

    if schema == "openai":
        details = raw.get("prompt_tokens_details") or {}
        cached = int(details.get("cached_tokens") or raw.get("cache_read_input_tokens") or 0)
        # OpenAI 口径：prompt_tokens 已含缓存命中，必须减掉，否则 input 会重复计费。
        return Usage(input_tokens=max(prompt - cached, 0), output_tokens=output, cache_read_tokens=cached)

    cache_read = int(raw.get("cache_read_input_tokens") or 0)
    cache_write = int(raw.get("cache_creation_input_tokens") or 0)
    return Usage(
        input_tokens=prompt,
        output_tokens=output,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
    )


def to_openai_tools(tools: list[ToolSchema]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            },
        }
        for tool in tools
    ]


def to_openai_messages(messages: list[Message]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for message in messages:
        if isinstance(message, (SystemMessage, DeveloperMessage)):
            # developer 角色在旧网关上不被识别，统一降级为 system（内容不变）。
            converted.append({"role": "system", "content": message.text})
        elif isinstance(message, AssistantMessage):
            entry: dict[str, Any] = {"role": "assistant", "content": message.text or None}
            calls = message.tool_calls
            if calls:
                entry["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": json.dumps(call.arguments, ensure_ascii=False),
                        },
                    }
                    for call in calls
                ]
            converted.append(entry)
        elif isinstance(message, UserMessage):
            converted.append({"role": "user", "content": _user_content(message)})
        else:
            converted.append(
                {
                    "role": "tool",
                    "tool_call_id": message.tool_call_id,
                    "content": message.text,
                }
            )
    return converted


def _user_content(message: UserMessage) -> str | list[dict[str, Any]]:
    if all(isinstance(block, TextBlock) for block in message.content):
        return message.text
    parts: list[dict[str, Any]] = []
    for block in message.content:
        if isinstance(block, TextBlock):
            parts.append({"type": "text", "text": block.text})
        elif isinstance(block, ImageBlock):
            url = block.url
            if url is None and block.data_base64:
                url = f"data:{block.media_type};base64,{block.data_base64}"
            if url is not None:
                parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


__all__ = [
    "LlmAdapter",
    "OpenAiCompatAdapter",
    "OpenAiCompatConfig",
    "http_error",
    "map_finish_reason",
    "to_openai_messages",
    "to_openai_tools",
    "to_usage",
]
