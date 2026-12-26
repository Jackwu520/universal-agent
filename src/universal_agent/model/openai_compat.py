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

import asyncio
import base64
import ipaddress
import json
import os
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, NamedTuple
from urllib.parse import urlparse
from urllib.request import url2pathname

import httpx
from pydantic import Field, SecretStr

from universal_agent.kernel.cancel import (
    Cancelled,
    CancelToken,
)
from universal_agent.kernel.errors import (
    ErrorCode,
    LlmError,
)
from universal_agent.model.adapter import LlmAdapter
from universal_agent.model.types import (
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


def is_loopback_url(base_url: str) -> bool:
    """这个 base_url 是不是指向本机——环回地址不该交给代理转发，也是隐私审计的权威判定。"""
    try:
        host = (urlparse(base_url).hostname or "").lower()
    except ValueError:
        return False
    if host in {"localhost", "::1"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# 兼容旧内部引用/测试导入。
_is_loopback = is_loopback_url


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
        trace_store: Any | None = None,
    ) -> None:
        self._config = config
        # 追踪器只在最终发请求处旁路记录；None 时与引入前逐字一致。
        self._trace_store = trace_store
        self._owns_client = client is None
        # 环回地址绝不能走代理：httpx 默认 `trust_env=True`，在 Windows 上会读到系统代理
        # 设置，本地 Ollama 的请求被代理转手后返回 **502 且响应体为空**——看不出是代理问题，
        # 只会看到"模型挂了"。所以指向 127.0.0.1 / localhost / ::1 时强制不读环境代理。
        self._client = client or httpx.AsyncClient(
            transport=transport,
            timeout=config.timeout,
            trust_env=not is_loopback_url(config.base_url),
        )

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

    def build_payload(self, request: LlmRequest) -> dict[str, Any]:
        """真正提交给 Provider 的 JSON body。追踪记录复用这份，杜绝"记录与发送不一致"。"""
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

    def _payload(self, request: LlmRequest) -> dict[str, Any]:
        """兼容旧内部调用名；语义与 `build_payload` 完全相同。"""
        return self.build_payload(request)

    # —— 流 ——

    async def stream(
        self, request: LlmRequest, *, cancel: CancelToken | None = None
    ) -> AsyncIterator[StreamChunk]:
        if cancel is not None:
            cancel.raise_if_cancelled()

        # 追踪使用与真正 HTTP body 同一个 payload；begin 失败返回 None，不影响发送。
        payload = self.build_payload(request)
        handle = (
            self._trace_store.begin(request, payload) if self._trace_store is not None else None
        )
        url = self._config.base_url.rstrip("/") + "/chat/completions"
        try:
            try:
                async with self._client.stream(
                    "POST",
                    url,
                    json=payload,
                    headers=self._headers(request),
                    timeout=httpx.Timeout(self._config.timeout, connect=10.0),
                ) as response:
                    if response.status_code >= 400:
                        body = (await response.aread()).decode("utf-8", "replace")
                        raise http_error(response.status_code, body)
                    async for chunk in self._parse(response, cancel):
                        if handle is not None:
                            handle.on_chunk(chunk)
                        yield chunk
                if handle is not None:
                    handle.finish()
            except httpx.TimeoutException as exc:
                if handle is not None:
                    handle.finish(error=exc)
                raise LlmError(
                    "llm request timed out", code=ErrorCode.LLM_TIMEOUT, retryable=True
                ) from exc
            except httpx.HTTPError as exc:
                if handle is not None:
                    handle.finish(error=exc)
                raise LlmError(
                    f"llm transport error: {exc}", code=ErrorCode.LLM_HTTP_ERROR, retryable=True
                ) from exc
        except BaseException as exc:
            if handle is not None:
                handle.finish(
                    error=exc,
                    cancelled=isinstance(exc, (asyncio.CancelledError, Cancelled)),
                )
            raise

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


_OVERFLOW_HINTS = (
    "context length",
    "context_length_exceeded",
    "maximum context",
    "too many tokens",
    "prompt is too long",
    "prompt too long",
    "exceeds the maximum",
    "reduce the length",
)


def is_overflow(status: int, body: str) -> bool:
    """这次 400 是"装不下"还是"写错了"。

    必须按 body 判而不是按状态码：各家网关把超限也塞进 400，与真正的参数错误同码。
    区分不开的后果有两个，都很糟——把它当参数错误，一次长会话直接废掉；把它当超限，
    每次参数写错都白白多压一次上下文。
    """
    if status not in (400, 413):
        return False
    lowered = body.lower()
    return any(hint in lowered for hint in _OVERFLOW_HINTS)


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
    if is_overflow(status, body):
        # retryable=False 是准确的：原样重发一定还超。调用方看到这个码应当先压缩再发。
        return LlmError(
            "context window exceeded",
            code=ErrorCode.CONTEXT_OVERFLOW,
            retryable=False,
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
        # `reasoning_tokens` 已包含在 `completion_tokens` 里，这里只做拆分视图（不计入 total）。
        completion = raw.get("completion_tokens_details")
        reasoning = (
            int(completion.get("reasoning_tokens") or 0) if isinstance(completion, Mapping) else 0
        )
        # OpenAI 口径：prompt_tokens 已含缓存命中，必须减掉，否则 input 会重复计费。
        return Usage(
            input_tokens=max(prompt - cached, 0),
            output_tokens=output,
            cache_read_tokens=cached,
            reasoning_tokens=reasoning,
        )

    cache_read = int(raw.get("cache_read_input_tokens") or 0)
    cache_write = int(raw.get("cache_creation_input_tokens") or 0)
    # anthropic 口径不拆分推理 token（输出已含推理），恒为 0。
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
    # 连续几条工具结果带的图先攒着，等这一串结束再合成**一条** user 消息（见 `_flush_pictures`）。
    pictures: list[_Picture] = []
    call_names: dict[str, str] = {}
    # 这一串里有几条工具结果。几条结果里只有一张图发得出去时，"上面那条"会指错结果。
    results = 0

    for message in messages:
        if isinstance(message, (SystemMessage, DeveloperMessage)):
            _flush_pictures(converted, pictures, call_names, results)
            results = 0
            # developer 角色在旧网关上不被识别，统一降级为 system（内容不变）。
            converted.append({"role": "system", "content": message.text})
        elif isinstance(message, AssistantMessage):
            _flush_pictures(converted, pictures, call_names, results)
            results = 0
            entry: dict[str, Any] = {"role": "assistant", "content": message.text or None}
            calls = message.tool_calls
            if calls:
                call_names = {call.id: call.name for call in calls}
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
            _flush_pictures(converted, pictures, call_names, results)
            results = 0
            converted.append({"role": "user", "content": _user_content(message)})
        else:
            results += 1
            content = message.text
            images = message.images
            readable: list[dict[str, Any]] = []
            if images:
                # OpenAI 的 `tool` 角色只收字符串，图片必须换一条消息送。
                # 拆成 `user(说明 + 图)` 是唯一被各家网关一致接受的做法
                # （实测 ollama /v1 接受 tool → user(文本+图) 这个顺序）；
                # 几条结果都带图时**不能**"tool、图、tool、图"地插：严格的网关要求
                # 同一次 assistant(tool_calls) 的 tool 结果连在一起，中间插 user 会被拒。
                readable = [
                    {"type": "image_url", "image_url": {"url": url}}
                    for block in images
                    if (url := _image_url(block)) is not None
                ]
                pictures.extend(_Picture(part, message.tool_call_id) for part in readable)
                # 读不到的图必须在**这条结果自己**的文字里说明。悄悄丢掉的话，
                # 文字里还写着"已附图"，模型会以为自己看过了画面。
                missing = len(images) - len(readable)
                if missing:
                    content += "\n\n" + _unreadable_notice(missing, seen=len(readable))
            converted.append(
                {
                    "role": "tool",
                    "tool_call_id": message.tool_call_id,
                    "content": content,
                }
            )
    _flush_pictures(converted, pictures, call_names, results)
    return converted


class _Picture(NamedTuple):
    """一张已经读成 URL 的图，和它所属的工具调用 id。"""

    part: dict[str, Any]
    call_id: str


def _flush_pictures(
    converted: list[dict[str, Any]],
    pictures: list[_Picture],
    call_names: Mapping[str, str],
    results: int,
) -> None:
    """把攒下的图合成一条 user 消息，接在这一串工具结果**之后**；没有图就什么都不发。

    只有一句"下面是截图"却没有任何图的 user 消息，会让模型以为自己看过了画面。
    """
    if not pictures:
        return
    converted.append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": _image_follow_up(pictures, call_names, results)},
                *(picture.part for picture in pictures),
            ],
        }
    )
    pictures.clear()


# 附图前面必须有一句话说明它属于哪次调用：工具可能连续返回两张图，
# 而模型看到的是"一条 user 消息"，没有这句它就不知道图是哪一步产生的。
_IMAGE_FOLLOW_UP = "上面那条工具结果附带了截图，现在给你看。"


def _image_follow_up(
    pictures: Sequence[_Picture], call_names: Mapping[str, str], results: int
) -> str:
    # 图片下标（从 1 数）按所属调用分组，保持第一次出现的先后。
    order: dict[str, list[int]] = {}
    for index, picture in enumerate(pictures, start=1):
        order.setdefault(picture.call_id, []).append(index)
    if results == 1:
        if len(pictures) == 1:
            return _IMAGE_FOLLOW_UP
        return f"上面那条工具结果附带了 {len(pictures)} 张截图，按先后顺序给你看。"
    # 几条结果里只有一张图发得出去时，"上面那条"指的是最后一条结果——不一定对。
    listed = "，".join(
        f"第 {'、'.join(str(index) for index in indexes)} 张来自"
        f" {call_names.get(call_id, '另一次工具调用')}"
        for call_id, indexes in order.items()
    )
    return f"这几条工具结果的截图按先后排列：{listed}。"


def _unreadable_notice(missing: int, *, seen: int) -> str:
    count = "一张" if missing == 1 else f"{missing} 张"
    if not seen:
        return (
            f"（**附图读取失败**：这条消息本来带{count}截图，但文件读不到"
            "——你没有看到画面，不要凭想象描述它。）"
        )
    return f"（这条消息带的截图里有 {missing} 张读不到，你看到的画面不完整。）"


def _file_url_to_path(url: str) -> Path:
    """`file:///E:/a/b.jpg` → `E:/a/b.jpg`（Windows），`file:///a/b.jpg` → `/a/b.jpg`。

    `url2pathname` 处理盘符与转义；Windows 上 parsed.path 会带一个前导 `/`，
    不去掉它会得到 `\\E:\\a\\b.jpg` 这种谁都打不开的路径。
    """
    path = url2pathname(urlparse(url).path)
    if os.name == "nt" and path.startswith("/"):
        path = path[1:]
    return Path(path)


def _image_url(block: ImageBlock) -> str | None:
    """把图片块变成可以放进请求的 URL。

    `file://` 要在**发请求这一刻**才读成 data URL：消息历史与日志里只存路径，
    否则一张 1080p 截图 base64 之后 3~4MB，会把 JSONL 撑成 GB 级。
    读不到就返回 None——一张丢了不该让整个请求失败（图和文字是两路证据）。
    """
    url = block.url
    if url is not None and url.startswith("file://"):
        try:
            raw = _file_url_to_path(url).read_bytes()
        except OSError:
            return None
        return f"data:{block.media_type};base64,{base64.b64encode(raw).decode('ascii')}"
    if url is not None:
        return url
    if block.data_base64:
        return f"data:{block.media_type};base64,{block.data_base64}"
    return None


def _user_content(message: UserMessage) -> str | list[dict[str, Any]]:
    # 程序说明（A01）：落盘时独立保存的随附件说明，**出口才渲染**——作为独立
    # text part 放在用户原话之前，带明确标记。模型能分清这不是用户的话；约束
    # 抽取、回查、展示消费的都是落盘的 content/text，天然看不到它。
    note_prefix: list[dict[str, Any]] = []
    if message.program_note:
        note_prefix.append(
            {"type": "text", "text": f"[程序说明·随附件自动生成]\n{message.program_note}"}
        )
    if not any(isinstance(block, ImageBlock) for block in message.content):
        if not note_prefix:
            return message.text
        return [*note_prefix, {"type": "text", "text": message.text}]
    parts: list[dict[str, Any]] = list(note_prefix)
    readable = 0
    missing = 0
    for block in message.content:
        if isinstance(block, TextBlock):
            parts.append({"type": "text", "text": block.text})
        elif isinstance(block, ImageBlock):
            url = _image_url(block)
            if url is not None:
                parts.append({"type": "image_url", "image_url": {"url": url}})
                readable += 1
            else:
                # 与工具附图同一条纪律：读不到要说出来，不能让模型以为图已经看过。
                missing += 1
    if missing:
        parts.append({"type": "text", "text": _unreadable_notice(missing, seen=readable)})
    return parts


__all__ = [
    "LlmAdapter",
    "OpenAiCompatAdapter",
    "OpenAiCompatConfig",
    "http_error",
    "is_overflow",
    "map_finish_reason",
    "to_openai_messages",
    "to_openai_tools",
    "to_usage",
]
