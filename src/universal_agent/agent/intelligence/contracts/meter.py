"""Token 记账与上下文压力。

记账口径必须统一，否则"这个会话烧了多少钱"永远算不对：`Usage` 四字段互斥，
`input_tokens` **不含**缓存命中部分。这里只做累加与压力估算，不做价格换算——
价格是配置，不是代码。
"""

from __future__ import annotations

from universal_agent.agent.intelligence.contracts.types import StrictModel, Usage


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

    def snapshot(self) -> MeterSnapshot:
        return self._snapshot
