"""时钟抽象。

存在的唯一理由：让"时间"在测试里可控。任何需要 `datetime.now()` 的模块都必须注入 `Clock`，
否则恢复类测试（torn tail、turn 超时）会变成靠 `sleep` 赌运气。
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime:
        """带时区的当前时间（UTC）。"""
        ...

    def monotonic(self) -> float:
        """单调秒数，用于测量耗时。"""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()


class FrozenClock:
    """测试用：时间只在 `advance()` 时前进。"""

    def __init__(self, start: datetime | None = None, monotonic_start: float = 1000.0) -> None:
        self._now = start or datetime(2026, 1, 1, tzinfo=UTC)
        self._monotonic = monotonic_start

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)
        self._monotonic += seconds


async def sleep(clock: Clock, seconds: float) -> None:
    """按注入时钟睡眠；FrozenClock 下不真的等待。

    生产路径不会用到 FrozenClock，所以这里只处理"是不是系统时钟"这一种分叉。
    """
    if isinstance(clock, FrozenClock):
        clock.advance(seconds)
        await asyncio.sleep(0)
        return
    await asyncio.sleep(seconds)
