"""Token 记账测试：四字段互斥、累加、上下文压力。"""

from __future__ import annotations

from universal_agent.agent.intelligence.contracts.meter import TokenMeter
from universal_agent.agent.intelligence.contracts.types import Usage


def test_usage_fields_add_up_without_double_counting() -> None:
    meter = TokenMeter(context_window=1000)

    meter.record(Usage(input_tokens=100, output_tokens=20, cache_read_tokens=300))
    meter.record(Usage(input_tokens=50, output_tokens=10, cache_write_tokens=200))

    snapshot = meter.snapshot()
    assert snapshot.calls == 2
    assert snapshot.input_tokens == 150
    assert snapshot.output_tokens == 30
    assert snapshot.cache_read_tokens == 300
    assert snapshot.cache_write_tokens == 200
    assert snapshot.last_prompt_tokens == 50
    assert snapshot.context_pressure == 0.05


def test_pressure_is_none_without_context_window() -> None:
    meter = TokenMeter()
    meter.record(Usage(input_tokens=10))

    assert meter.snapshot().context_pressure is None


def test_usage_addition_preserves_all_fields() -> None:
    total = Usage(input_tokens=1, output_tokens=2, cache_read_tokens=3, cache_write_tokens=4) + Usage(
        input_tokens=10, output_tokens=20, cache_read_tokens=30, cache_write_tokens=40
    )

    assert total == Usage(
        input_tokens=11, output_tokens=22, cache_read_tokens=33, cache_write_tokens=44
    )
    assert total.total() == 110
