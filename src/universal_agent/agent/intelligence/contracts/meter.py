"""Token 记账与上下文压力。

记账口径必须统一，否则"这个会话烧了多少钱"永远算不对：`Usage` 四字段互斥，
`input_tokens` **不含**缓存命中部分。这里只做累加与压力估算，不做价格换算——
价格是配置，不是代码。

`estimate()` 是**发请求前的保守估算**，不是真实 token 计数：真计数要 tokenizer，
而不同 provider 的 tokenizer 不同，引进来就是一份永远对不齐的依赖。所以这里用字符
启发式 + 偏保守的系数，只在"显式声明了 token 窗口"时才有调用方（见 DEC-002）。
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence

from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    Message,
    StrictModel,
    ToolSchema,
    Usage,
)

# 1 个 token 平均能装多少字符。**故意取小**（宁可多压不可溢出）：
# 中文与代码类内容实测 1 token 约 1~3 字符，取 2.5 会让估算偏大，代价只是早压一次，
# 而低估的代价是请求被网关打回 400、整个 turn 白跑。以后按 provider 校准只改这一个数。
_CHARS_PER_TOKEN = 2.5

# 每条消息的角色/结构开销（`<|im_start|>role` 一类的模板 token）。
# 不算进去时，几百条短消息的会话会被估算低估一大截。
_MESSAGE_OVERHEAD_TOKENS = 4


class MeterSnapshot(StrictModel):
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    last_prompt_tokens: int = 0
    context_pressure: float | None = None


class TokenMeter:
    def __init__(self, *, context_window: int | None = None) -> None:
        self._context_window = context_window
        self._snapshot = MeterSnapshot()

    def record(self, usage: Usage) -> None:
        current = self._snapshot
        self._snapshot = MeterSnapshot(
            calls=current.calls + 1,
            input_tokens=current.input_tokens + usage.input_tokens,
            output_tokens=current.output_tokens + usage.output_tokens,
            cache_read_tokens=current.cache_read_tokens + usage.cache_read_tokens,
            cache_write_tokens=current.cache_write_tokens + usage.cache_write_tokens,
            last_prompt_tokens=usage.input_tokens + usage.cache_read_tokens,
            context_pressure=self._pressure(usage),
        )

    def _pressure(self, usage: Usage) -> float | None:
        if not self._context_window:
            return None
        prompt = usage.input_tokens + usage.cache_read_tokens
        return round(prompt / self._context_window, 4)

    def estimate(self, messages: Sequence[Message], tools: Sequence[ToolSchema] = ()) -> int:
        """这次请求大概要占多少 token。**纯函数**：只读快照，不记账、不发请求。

        两段口径拼起来，取大者：

        1. **字符启发式**（下界）：消息文本 + assistant 的工具调用参数 + 每条消息的
           固定开销 + 工具 schema 的 `name + description + 参数 JSON`，统一按
           `_CHARS_PER_TOKEN` 折算。工具 schema 每步都要重发，它不是"一次性成本"，
           漏算它等于每一轮都低估同一份固定开销。
        2. **锚点校正**（上界）：`record()` 记下的上一次真实 prompt tokens。启发式对
           图片、多字节文本、provider 模板一律偏乐观，而真实用量是 provider 亲口说的。
           有锚点时取 `max(启发式, 锚点)`——估算只允许比现实大，不允许比现实小。

        为什么不是精确值：精确计数要引 tokenizer 依赖（各 provider 还不一样），
        本阶段只承诺"保守不溢出"（DEC-002 §6.3）。精度校准归 P3 真机契约回放。
        """
        chars = 0
        for message in messages:
            chars += len(message.text)
            if isinstance(message, AssistantMessage):
                # 工具调用参数只在流里，不在 `message.text` 里，但对 gateway 是实打实的
                # 输入 token。不数它，一个"读整个文件"的调用就能让估算差出几千 token。
                for call in message.tool_calls:
                    chars += len(call.name) + len(_json_len(call.arguments))
        for tool in tools:
            chars += len(tool.name) + len(tool.description) + len(_json_len(tool.parameters))

        heuristic = math.ceil(chars / _CHARS_PER_TOKEN) + _MESSAGE_OVERHEAD_TOKENS * len(messages)
        return max(heuristic, self._snapshot.last_prompt_tokens)

    def snapshot(self) -> MeterSnapshot:
        return self._snapshot


def _json_len(value: object) -> str:
    """把参数对象渲染成与请求里等价的字符串，只用来数字符。`sort_keys` 让结果稳定。"""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        # 参数里塞了不可序列化的东西时不许抛：估算失败不能反过来弄坏调用方。
        return str(value)
