"""真实 LLM 适配器：OpenAI-compatible /chat/completions。

对应 DeepSeek Harness 的 packages/llm/llm-deepseek/src/adapter.ts：
Harness 用一个 LlmAdapter 把"内部消息模型"翻译成"provider 的 wire 格式"，
再把 provider 的响应翻译回内部模型。适配器的全部工作就是**两向翻译 + 传输容错**。

    Harness 侧                             我们这一版
    LlmAdapter.stream()                    LLM.chat()
    adapter.stream(request)                OpenAICompatibleLLM.chat(messages, tools, request_key)
    dsh-llm 的 TokenUsage                  agent.llm.TokenUsage
    provider 的 SSE 增量                   一次非流式 JSON（流式列为 TODO）

第 8 阶段接入真实 provider 后，才第一次出现三类"只有在真实网络里才有"的问题，
它们都不是 mock 能暴露的，所以每一条都要单独讲：

1. **wire 格式不对称**
   内部 Message(tool_calls=[...]) 是一等公民；OpenAI 要求
   assistant.tool_calls[].function.arguments 是**JSON 字符串**（不是对象），
   同时 tool 消息必须带 tool_call_id 才能配对上。翻译错了，模型看到的是
   "一个没有结果的工具请求"，多数 provider 会直接 400。

2. **usage 口径不对称**
   OpenAI 的 prompt_tokens **包含**缓存命中部分，而我们的 TokenUsage 四个桶
   不重叠。所以 input_tokens = prompt_tokens - cached_tokens - cache_write。
   不减这一步，total() 会把缓存重复计价，锚点直接虚高。

3. **传输层的真实脾气**
   - 网关可能要路由头（本 provider 要 `x-opencode-session`，缺了 400）
   - CDN/WAF 会拦默认 User-Agent（Cloudflare 1010）
   - 429/5xx/超时可以重试，4xx 重试只是浪费钱
   这些都不是"业务逻辑"，但少了任何一条，Agent 都跑不起来。

一个刻意的取舍：**不引入 requests/httpx 依赖**，用标准库 urllib。
传输被抽成 transport 函数，测试注入假的实现就能离线验证全部翻译逻辑，
真实网络只影响"那一个函数"。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .base import LLMResponse, Message, TokenUsage, ToolCall
from ..request import CallConfig

# transport 的契约：给 URL/头/请求体/超时，返回 (HTTP 状态码, 响应体字节)。
# 返回状态码而不是抛异常，是为了让"重试策略"和"HTTP 细节"解耦：
# 换 requests / httpx / 测试假实现，都只需要满足这一个签名。
Transport = Callable[[str, dict[str, str], bytes, float], "tuple[int, bytes]"]

# 可重试的状态码：限流 + 网关/服务端临时故障。
# 400/401/403/404 不重试——它们重试一万次也是同样的结果，只会多花钱。
RETRYABLE_STATUS = frozenset({408, 409, 429, 500, 502, 503, 504})

DEFAULT_USER_AGENT = "universal-agent/0.1 (python-urllib)"

# usage 的记账口径（不是 wire 格式）。新增 provider 时在这里加一条，并补映射函数。
USAGE_SCHEMAS = ("openai", "anthropic")


class LLMError(RuntimeError):
    """provider 调用失败。status=None 表示没拿到 HTTP 响应（网络层失败）。"""

    def __init__(self, message: str, status: Optional[int] = None, code: Optional[str] = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code

    def __str__(self) -> str:  # pragma: no cover - 只为日志好看
        parts = [super().__str__()]
        if self.status is not None:
            parts.append(f"status={self.status}")
        if self.code:
            parts.append(f"code={self.code}")
        return " | ".join(parts)


# ---------------------------------------------------------------------------
# 1. 配置
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OpenAIConfig:
    """一个 OpenAI-compatible 端点的连接参数。

    session_header 是本 provider 的特殊要求：网关用这个头做**会话黏性路由**。
    没有它，同一会话的请求可能被派到不同后端，KV cache 全部落空；
    有了它，第二次请求才能命中第一次写下的前缀（我们已实测到 cached_tokens>0）。
    """

    base_url: str
    api_key: str
    model: str
    provider: str = "openai-compatible"
    timeout: float = 120.0
    max_retries: int = 2          # 总尝试次数 = max_retries + 1
    retry_backoff: float = 1.5    # 指数退避基数（秒）
    max_tokens: Optional[int] = None
    temperature: Optional[float] = None
    session_header: Optional[str] = None
    user_agent: str = DEFAULT_USER_AGENT
    extra_headers: dict[str, str] = field(default_factory=dict)
    # usage 的**记账口径**，与 wire 格式无关：
    #   openai    prompt_tokens 含缓存 → 必须做减法
    #   anthropic input_tokens 不含缓存 → 直接取用，做减法反而算错
    # 很多网关用 OpenAI 的 wire 格式转卖 Claude，usage 却是 Anthropic 口径，
    # 所以这两个维度必须能分别配置。
    usage_schema: str = "openai"

    def __post_init__(self) -> None:
        if self.usage_schema not in USAGE_SCHEMAS:
            raise LLMError(
                f"未知 usage_schema: {self.usage_schema}（可选: {', '.join(USAGE_SCHEMAS)}）"
            )

    @property
    def chat_url(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"

    def call_config(self) -> CallConfig:
        """转成 Agent 侧的 CallConfig。

        这一步不是形式主义：call_config 会进 request/header，
        决定"两条请求算不算同一个 series"。provider/model 写错，
        前缀缓存分析就全错。
        """
        return CallConfig(
            provider=self.provider,
            model=self.model,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
        )

    @classmethod
    def from_env(cls, env: Optional[dict[str, str]] = None) -> "OpenAIConfig":
        """从环境变量构造。缺少任何一项都直接报错——不要给 API key 编默认值。"""
        e = os.environ if env is None else env
        base_url = e.get("UA_LLM_BASE_URL", "")
        api_key = e.get("UA_LLM_API_KEY", "")
        model = e.get("UA_LLM_MODEL", "")
        missing = [
            name
            for name, value in (
                ("UA_LLM_BASE_URL", base_url),
                ("UA_LLM_API_KEY", api_key),
                ("UA_LLM_MODEL", model),
            )
            if not value
        ]
        if missing:
            raise LLMError(f"缺少环境变量: {', '.join(missing)}（可写在 .env）")
        return cls(
            base_url=base_url,
            api_key=api_key,
            model=model,
            provider=e.get("UA_LLM_PROVIDER", "openai-compatible"),
            timeout=float(e.get("UA_LLM_TIMEOUT", "120")),
            max_retries=int(e.get("UA_LLM_MAX_RETRIES", "2")),
            max_tokens=int(e["UA_LLM_MAX_TOKENS"]) if e.get("UA_LLM_MAX_TOKENS") else None,
            session_header=e.get("UA_LLM_SESSION_HEADER") or None,
            usage_schema=e.get("UA_LLM_USAGE_SCHEMA", "openai"),
        )


def load_env_file(path: str = ".env") -> dict[str, str]:
    """极简 .env 读取（不引第三方依赖）。

    只支持 KEY=VALUE 与 # 注释；已存在的环境变量优先（12-factor 惯例：
    进程环境覆盖文件，方便临时切模型而不改文件）。
    """
    loaded: dict[str, str] = {}
    if not os.path.exists(path):
        return loaded
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            loaded[key] = value
            os.environ.setdefault(key, value)
    return loaded


# ---------------------------------------------------------------------------
# 2. 传输层（唯一碰网络的地方）
# ---------------------------------------------------------------------------


def urllib_transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
    """标准库 POST。HTTP 错误也不抛，统一返回状态码给上层判断。"""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:  # 4xx/5xx 也带响应体，必须读出来
        return exc.code, exc.read()
    except urllib.error.URLError as exc:  # DNS / 连接 / TLS 失败
        raise LLMError(f"网络错误: {exc.reason}") from exc


# ---------------------------------------------------------------------------
# 3. 适配器：两向翻译
# ---------------------------------------------------------------------------


class OpenAICompatibleLLM:
    """OpenAI /chat/completions 适配器。

    注意它是**无状态**的（除了统计计数）：消息从 Agent 每次完整传入，
    适配器不做任何自己的历史缓存。历史只有一个权威来源——Session 日志。
    适配器一旦自己攒历史，压缩之后的视图就会和它不一致。
    """

    def __init__(
        self,
        config: OpenAIConfig,
        transport: Transport = urllib_transport,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.transport = transport
        self.sleep = sleep
        self.call_count = 0
        self.last_usage: Optional[TokenUsage] = None

    # ---------- 对外 ----------

    def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]],
        request_key: str | None = None,
    ) -> LLMResponse:
        payload = self.build_payload(messages, tools)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = self.build_headers(request_key)

        data = self._post_with_retry(body, headers)
        response = self.parse_response(data)
        self.call_count += 1
        self.last_usage = response.usage
        return response

    # ---------- 请求翻译 ----------

    def build_payload(self, messages: list[Message], tools: list[dict[str, Any]]) -> dict[str, Any]:
        """内部消息 → wire 请求体。

        三条容易写错的规则：
        1. tools 为空时**整个字段省略**，不要发 `"tools": []`。
           空数组和"没有这个字段"在部分网关里语义不同，还会让
           request/header 的 canonical 形式出现伪差异。
        2. assistant 带 tool_calls 时，content 允许为 null；但如果直接丢字段，
           一些 provider 会拒绝这条消息。这里保留 content（空则 None）。
        3. arguments 必须序列化成**字符串**。内部是 dict，直接发 dict 会被 400。
        """
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": [self._wire_message(m) for m in messages],
        }
        if tools:
            payload["tools"] = [
                {"type": "function", "function": dict(spec)} for spec in tools
            ]
            payload["tool_choice"] = "auto"
        if self.config.max_tokens is not None:
            payload["max_tokens"] = self.config.max_tokens
        if self.config.temperature is not None:
            payload["temperature"] = self.config.temperature
        return payload

    def _wire_message(self, message: Message) -> dict[str, Any]:
        if message.role == "tool":
            return {
                "role": "tool",
                "content": message.content,
                "tool_call_id": message.tool_call_id or "",
            }
        if message.role == "assistant" and message.tool_calls:
            return {
                "role": "assistant",
                "content": message.content or None,
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": json.dumps(call.arguments, ensure_ascii=False),
                        },
                    }
                    for call in message.tool_calls
                ],
            }
        return {"role": message.role, "content": message.content}

    def build_headers(self, request_key: str | None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.config.user_agent,
        }
        if self.config.session_header and request_key:
            headers[self.config.session_header] = request_key
        headers.update(self.config.extra_headers)
        return headers

    # ---------- 响应翻译 ----------

    def parse_response(self, data: dict[str, Any]) -> LLMResponse:
        choices = data.get("choices") or []
        if not choices:
            raise LLMError(f"响应缺少 choices: {json.dumps(data, ensure_ascii=False)[:300]}")

        choice = choices[0]
        message = choice.get("message") or {}
        content = message.get("content") or ""
        # 推理模型可能把思考过程放在 reasoning_content，正文仍可能在 content。
        # 我们只把正文当答案；reasoning 仅通过 usage 的 reasoning_tokens 计数。
        usage = _map_usage(data.get("usage") or {}, self.config.usage_schema)
        return LLMResponse(
            content=content,
            tool_calls=[_parse_tool_call(tc) for tc in (message.get("tool_calls") or [])],
            usage=usage,
            finish_reason=choice.get("finish_reason"),
        )

    # ---------- 传输 ----------

    def _post_with_retry(self, body: bytes, headers: dict[str, str]) -> dict[str, Any]:
        last_error: Optional[LLMError] = None
        attempts = self.config.max_retries + 1
        for attempt in range(attempts):
            try:
                status, raw = self.transport(
                    self.config.chat_url, headers, body, self.config.timeout
                )
            except LLMError as exc:  # 网络层失败：可重试
                last_error = exc
            else:
                if status == 200:
                    return _decode_json(raw)
                error = LLMError(
                    _describe_error(raw), status=status, code=_error_code(raw)
                )
                if status not in RETRYABLE_STATUS:
                    raise error
                last_error = error

            if attempt < attempts - 1:
                # 指数退避：1.5s、3s、6s…（真实网关的限流窗口常是秒级）
                self.sleep(self.config.retry_backoff * (2**attempt))

        assert last_error is not None
        raise LLMError(
            f"重试 {attempts} 次仍失败: {last_error}", status=last_error.status, code=last_error.code
        )


# ---------------------------------------------------------------------------
# 4. 翻译辅助（单独成函数，便于逐条测试）
# ---------------------------------------------------------------------------


def _decode_json(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LLMError(f"响应不是合法 JSON: {raw[:200]!r}") from exc
    if not isinstance(data, dict):
        raise LLMError("响应顶层不是对象")
    return data


def _parse_tool_call(raw: dict[str, Any]) -> ToolCall:
    function = raw.get("function") or {}
    arguments_text = function.get("arguments")
    arguments: dict[str, Any] = {}
    error: Optional[str] = None
    if isinstance(arguments_text, dict):  # 少数网关直接给对象
        arguments = arguments_text
    elif isinstance(arguments_text, str) and arguments_text.strip():
        try:
            parsed = json.loads(arguments_text)
        except json.JSONDecodeError as exc:
            error = f"arguments 不是合法 JSON: {exc}"
        else:
            if isinstance(parsed, dict):
                arguments = parsed
            else:
                error = "arguments 解析结果不是对象"
    return ToolCall(
        id=raw.get("id") or "",
        name=function.get("name") or "",
        arguments=arguments,
        arguments_error=error,
    )


def _map_usage(usage: dict[str, Any], schema: str = "openai") -> TokenUsage:
    """provider usage → 内部四桶（不重叠）。

    为什么必须分口径：四桶不重叠是我们的内部约定，而各家 provider 的
    "输入总量"含义不同。用同一个公式套两家，必然有一家算错。

    openai 口径（实测本网关）：
        prompt_tokens=2210, completion_tokens=31,
        prompt_tokens_details.cached_tokens=2176
        prompt_tokens **含**缓存 → input = prompt − cached − cache_write

    anthropic 口径：
        input_tokens=34, cache_read_input_tokens=2176,
        cache_creation_input_tokens=0, output_tokens=31
        input_tokens **不含**缓存 → 直接取用；再做减法就变成 0 或负数

    不变量（测试守住）：total() == 该 provider 的"输入总量 + 输出"，
    无论走哪条分支，都不允许把同一批 token 计两次。
    """
    if schema == "anthropic":
        return _map_usage_anthropic(usage)
    if schema == "openai":
        return _map_usage_openai(usage)
    raise LLMError(f"未知 usage_schema: {schema}（可选: {', '.join(USAGE_SCHEMAS)}）")


def _map_usage_openai(usage: dict[str, Any]) -> TokenUsage:
    prompt_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    completion_tokens = int(
        usage.get("completion_tokens") or usage.get("output_tokens") or 0
    )

    details = usage.get("prompt_tokens_details") or {}
    cached = int(details.get("cached_tokens") or 0)
    cache_write = int(details.get("cache_creation_tokens") or 0)

    # 兼容网关自定义块（opencode 等）：只在标准字段缺失时兜底，
    # 避免两套字段同时存在时重复累加。
    vendor = (usage.get("opencode") or {}).get("tokens") or {}
    if not cached:
        cached = int(vendor.get("cache_read") or 0)
    if not cache_write:
        cache_write = int(vendor.get("cache_write_5m") or 0) + int(
            vendor.get("cache_write_1h") or 0
        )

    completion_details = usage.get("completion_tokens_details") or {}
    reasoning = int(completion_details.get("reasoning_tokens") or vendor.get("reasoning") or 0)

    uncached = max(0, prompt_tokens - cached - cache_write)
    return TokenUsage(
        input_tokens=uncached,
        output_tokens=completion_tokens,
        cache_read_tokens=cached,
        cache_write_tokens=cache_write,
        reasoning_tokens=reasoning,
    )


def _map_usage_anthropic(usage: dict[str, Any]) -> TokenUsage:
    """Anthropic 口径：三个输入桶本来就是分开报的，不需要拆。

    一个容易踩的坑：全缓存命中时 input_tokens 可能是 0（甚至只报
    cache_read_input_tokens），这时候"和为 0"是正常的，不要当成解析失败。
    """
    return TokenUsage(
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
        cache_write_tokens=int(usage.get("cache_creation_input_tokens") or 0),
    )


def _error_code(raw: bytes) -> Optional[str]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    error = data.get("error")
    if isinstance(error, dict):
        return error.get("type") or error.get("code")
    return None


def _describe_error(raw: bytes) -> str:
    """把 provider 的错误体压成一句人话。保留原文前 300 字，方便排障。"""
    text = raw.decode("utf-8", errors="replace")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return f"provider 返回错误: {text[:300]}"
    error = data.get("error")
    if isinstance(error, dict):
        return f"{error.get('type', 'error')}: {error.get('message', '')}"
    return f"provider 返回错误: {text[:300]}"
