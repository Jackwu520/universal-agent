"""时钟抽象。

存在的唯一理由：让"时间"在测试里可控。任何需要 `datetime.now()` 的模块都必须注入 `Clock`，
否则恢复类测试（torn tail、turn 超时）会变成靠 `sleep` 赌运气。
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import UTC, datetime, timedelta, tzinfo
from datetime import time as dt_time
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def to_utc(value: datetime) -> datetime:
    """统一转成带时区的 UTC。naive 时间直接拒绝，不猜本机时区。"""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(UTC)


def local_datetime(now: datetime, timezone_name: str) -> datetime:
    """按 IANA 时区将 UTC 时刻换算为本地时间（配置类委托入口）。"""
    return to_utc(now).astimezone(resolve_timezone(timezone_name))


def parse_hhmm(value: str, *, strict: bool = True, field_name: str = "time") -> dt_time:
    """解析本地 `HH:MM` 时间，按调用方口径保留严格度与错误文案。

    - `strict=True`（heartbeat / settings）：正则强制两位 `HH:MM`，错误文案
      `time must be HH:MM, got {value!r}`；
    - `strict=False`（proactive）：`split(':')` + `int()` 宽松解析，接受 `9:5`
      与空白，错误文案带 `{field_name}` 前缀，越界报 `{field_name} out of range`。
    """
    if strict:
        match = _HHMM_RE.match(value.strip())
        if match is None:
            raise ValueError(f"time must be HH:MM, got {value!r}")
        return dt_time(int(match.group(1)), int(match.group(2)))
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"{field_name} must be HH:MM, got {value!r}")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError as exc:
        raise ValueError(f"{field_name} must be HH:MM, got {value!r}") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"{field_name} out of range: {value!r}")
    return dt_time(hour=hour, minute=minute)


def in_dnd_window(start: dt_time, end: dt_time, local: dt_time) -> bool:
    """免打扰时间窗判定：支持跨午夜，起止相同视为未启用。"""
    if start == end:
        return False
    if start < end:
        return start <= local < end
    return local >= start or local < end


def resolve_timezone(name: str) -> ZoneInfo:
    """解析 IANA 时区名；未知时区明确报错。"""
    raw = (name or "").strip()
    if not raw:
        raise ValueError("timezone must not be empty")
    try:
        return ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone: {name!r}") from exc


def parse_iso_utc(value: str, *, naive_timezone: tzinfo | None = None) -> datetime:
    """解析 ISO 8601 时间并转成 UTC。

    末尾 `Z` 归一为 `+00:00`；不带时区时按 `naive_timezone` 补齐，未指定则按
    本机时区（用户输入语义）。传入 `UTC` 表示 API/数据契约按 UTC 解释 naive 时间。
    """
    raw = (value or "").strip()
    if not raw:
        raise ValueError("时间不能为空")
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"时间格式不对：{value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=naive_timezone or datetime.now().astimezone().tzinfo or UTC)
    return parsed.astimezone(UTC)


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
