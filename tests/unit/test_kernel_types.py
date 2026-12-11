"""ids / clock 的最小契约测试。"""

from __future__ import annotations

from datetime import UTC, datetime

from universal_agent.agent.kernel.types.clock import FrozenClock, SystemClock
from universal_agent.agent.kernel.types.ids import new_session_id


def test_session_id_is_sortable_and_unique() -> None:
    moment = datetime(2026, 12, 3, 4, 5, 6, tzinfo=UTC)

    first = new_session_id(moment)
    second = new_session_id(moment)

    assert first.startswith("s_20261203T040506_")
    assert first != second
    assert len(first) == len("s_20261203T040506_") + 6


def test_frozen_clock_advances_both_scales() -> None:
    clock = FrozenClock()
    before = clock.monotonic()

    clock.advance(2.5)

    assert clock.monotonic() - before == 2.5
    assert clock.now().year == 2026


def test_system_clock_returns_aware_utc() -> None:
    now = SystemClock().now()

    assert now.tzinfo is not None
    assert now.utcoffset() is not None
