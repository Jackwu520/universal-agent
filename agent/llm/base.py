"""LLM 层：定义模型接口 + 一个规则驱动的 mock 实现。

对应 DeepSeek Harness 的 packages/llm/llm：
Harness 用 LlmAdapter.stream() 抽象不同 provider；
我们第一阶段只需要一个最小 chat() 接口，先用 mock 把循环跑通。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ToolCall:
    """模型提出的一次工具调用。对应 Harness 的 ToolCallBlock。

    arguments_error：真实 provider 会返回 arguments 的**原始 JSON 字符串**，
    模型偶尔会产出非法 JSON（多一个逗号、少一个括号）。这不是异常，
    而是"模型犯的一个可恢复的错"：我们记下错误、用空参数去执行，
    让工具执行器把错误当结果回给模型，由模型自己修正。
    直接抛异常会炸穿整个 Agent Loop——这是真实适配器必须处理的边界。
    """

    id: str
    name: str
    arguments: dict[str, Any]
    arguments_error: str | None = None


@dataclass
class Message:
    """会话中的一条消息。role: system | user | assistant | tool。"""

    role: str
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None


@dataclass
class TokenUsage:
    """一次模型调用的用量。对应 Harness dsh-llm 的 TokenUsage。

    四个桶是不重叠的（reasoning 已包含在 output 里，不重复累加）：
        input_tokens        未命中缓存的输入
        cache_read_tokens   从 KV cache 读到的输入
        cache_write_tokens  写入 cache 的输入
        output_tokens       输出（含 reasoning）

    Harness 的 usageTokens() = input + cacheRead + cacheWrite + output。
    我们把它做成方法，避免两处口径不一致。
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0

    def total(self) -> int:
        """provider 视角的请求+响应总量（不含 reasoning 二次累加）。"""
        return (
            self.input_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
            + self.output_tokens
        )


@dataclass
class LLMResponse:
    """模型一次返回：要么是文本，要么是工具调用（或两者都有）。"""

    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: TokenUsage | None = None  # provider 上报的用量；mock 没有，故为 None
    finish_reason: str | None = None  # stop | tool_calls | length | content_filter


class LLM(Protocol):
    """LLM 接口：任何实现只要提供 chat() 就能接入 Agent。

    这就是我们版本的『能力 seam』——Agent 只依赖这个接口，
    不知道背后是 mock、Ollama 还是 OpenAI。

    request_key：本次调用所属的**路由亲和键**（一次会话一个稳定值）。
    它不是消息内容、不进 header，但真实 provider 往往靠它把同一会话的
    请求黏到同一台后端——前缀 KV cache 命中的前提就是"同一份前缀落在
    同一个缓存上"。Harness 的 request series 管"字节前缀是否可复用"，
    request_key 管"复用请求被路由到哪里"，两者缺一不可。
    mock 忽略它。
    """

    def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]],
        request_key: str | None = None,
    ) -> LLMResponse: ...


class MockLLM:
    """规则驱动的假模型，用来在无 API/无网络的情况下验证 Agent Loop。

    行为：
    - 看到用户提到"天气"且注册了 get_weather → 返回 tool call
    - 看到用户提到"计算"且注册了 calculator → 返回 tool call
    - 看到最后一条是 tool 消息（工具结果已回）→ 给出最终回答
    - 其他情况 → 简单回显
    """

    def __init__(self) -> None:
        self.calls = 0
        self.last_request_key: str | None = None

    def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]],
        request_key: str | None = None,
    ) -> LLMResponse:
        self.calls += 1
        self.last_request_key = request_key
        last = messages[-1]

        # 工具结果已经回到会话 → 模型基于它继续推理，产出最终答案
        if last.role == "tool":
            return LLMResponse(content=f"已完成，结果是：{last.content}")

        text = last.content
        available = {tool["name"] for tool in tools}

        if "天气" in text and "get_weather" in available:
            city = "北京" if "北京" in text else ("上海" if "上海" in text else "北京")
            return LLMResponse(
                tool_calls=[
                    ToolCall(
                        id=f"call_{self.calls}",
                        name="get_weather",
                        arguments={"city": city},
                    )
                ]
            )

        if "计算" in text and "calculator" in available:
            expression = text.split("计算", 1)[-1].strip()
            return LLMResponse(
                tool_calls=[
                    ToolCall(
                        id=f"call_{self.calls}",
                        name="calculator",
                        arguments={"expression": expression},
                    )
                ]
            )

        return LLMResponse(content=f"(mock) 收到：{text}")
