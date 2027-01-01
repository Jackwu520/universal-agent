"""5 字段 cron 表达式：解析与下次触发计算（纯计算，不碰磁盘/事件循环）。

支持标准 5 字段：`分 时 日 月 周`，并支持 `*`、`*/n`、`a`、`a-b`、`a-b/n`、
`a/n`、逗号列表、月份/星期英文缩写（JAN–DEC / SUN–SAT）。

语义约定：

- 星期字段 0 与 7 都表示周日（1=周一 … 6=周六，7/0=周日）。
- 日与周同时受限（都非 `*`）时按 Vixie cron 习惯取**或**：任一匹配即触发；
  只有一个受限时按该字段匹配；两个都是 `*` 时每天匹配。
- 时间按 `timezone` 指定的 IANA 时区**墙上时间**解释；夏令时重复/空洞的解析
  复用 `contracts.resolve_local_time` 的既有语义（重复取较早一次，空洞平移到
  空洞后的第一个有效分钟）。
- 所有返回值均为带时区的 UTC `datetime`。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

_MONTH_NAMES = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}
_DOW_NAMES = {
    "SUN": 0,
    "MON": 1,
    "TUE": 2,
    "WED": 3,
    "THU": 4,
    "FRI": 5,
    "SAT": 6,
}


class CronError(ValueError):
    """cron 表达式非法或找不到下一次触发时刻。"""


@dataclass(frozen=True, slots=True)
class CronSpec:
    """解析后的 cron 规则。`weekdays` 用 0=周日 … 6=周六。"""

    expression: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    dom_wildcard: bool
    dow_wildcard: bool


def _parse_value(token: str, *, lo: int, hi: int, names: dict[str, int], field: str) -> int:
    raw = token.strip().upper()
    if not raw:
        raise CronError(f"cron {field} 字段含空项")
    if raw in names:
        return names[raw]
    try:
        value = int(raw)
    except ValueError as exc:
        raise CronError(f"cron {field} 字段值非法：{token!r}") from exc
    if value < lo or value > hi:
        raise CronError(f"cron {field} 字段越界（{lo}-{hi}）：{token!r}")
    return value


def _parse_field(
    raw: str,
    *,
    lo: int,
    hi: int,
    names: dict[str, int],
    field: str,
) -> tuple[frozenset[int], bool]:
    text = raw.strip()
    if not text:
        raise CronError(f"cron {field} 字段不能为空")
    wildcard = text == "*"
    values: set[int] = set()
    for part in text.split(","):
        item = part.strip()
        if not item:
            raise CronError(f"cron {field} 字段含空项：{raw!r}")
        step = 1
        base = item
        if "/" in item:
            base, step_raw = item.split("/", 1)
            if not step_raw.strip().isdigit():
                raise CronError(f"cron {field} 步长非法：{item!r}")
            step = int(step_raw.strip())
            if step <= 0:
                raise CronError(f"cron {field} 步长必须为正整数：{item!r}")
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            start_raw, end_raw = base.split("-", 1)
            start = _parse_value(start_raw, lo=lo, hi=hi, names=names, field=field)
            end = _parse_value(end_raw, lo=lo, hi=hi, names=names, field=field)
            if start > end:
                # 星期字段允许 FRI-SUN 这类的环绕写法（5-0/7）：按环形展开。
                if field == "周" and lo == 0:
                    values.update(range(start, hi + 1))
                    values.update(range(lo, end + 1))
                    continue
                raise CronError(f"cron {field} 范围起点大于终点：{item!r}")
        else:
            start = _parse_value(base, lo=lo, hi=hi, names=names, field=field)
            end = hi if "/" in item else start
        values.update(range(start, end + 1, step))
    if field == "周" and 7 in values:
        values.discard(7)
        values.add(0)
    if not values:
        raise CronError(f"cron {field} 字段未匹配任何值：{raw!r}")
    return frozenset(values), wildcard


def parse_cron(expression: str) -> CronSpec:
    """解析 5 字段 cron；语法错误抛 `CronError`。"""
    if not isinstance(expression, str):
        raise CronError("cron 表达式必须是字符串")
    normalized = " ".join(expression.split())
    parts = normalized.split(" ")
    if len(parts) != 5:
        raise CronError("cron 表达式必须是 5 个字段（分 时 日 月 周），例如 `*/15 9-18 * * 1-5`")
    minute_raw, hour_raw, day_raw, month_raw, dow_raw = parts
    minutes, _ = _parse_field(minute_raw, lo=0, hi=59, names={}, field="分")
    hours, _ = _parse_field(hour_raw, lo=0, hi=23, names={}, field="时")
    days, dom_wildcard = _parse_field(day_raw, lo=1, hi=31, names={}, field="日")
    months, _ = _parse_field(month_raw, lo=1, hi=12, names=_MONTH_NAMES, field="月")
    weekdays, dow_wildcard = _parse_field(dow_raw, lo=0, hi=7, names=_DOW_NAMES, field="周")
    return CronSpec(
        expression=normalized,
        minutes=minutes,
        hours=hours,
        days=days,
        months=months,
        weekdays=weekdays,
        dom_wildcard=dom_wildcard,
        dow_wildcard=dow_wildcard,
    )


def _day_matches(spec: CronSpec, day: date) -> bool:
    dom_ok = day.day in spec.days
    dow = day.isoweekday() % 7  # Mon=1..Sat=6, Sun=7 -> 0
    dow_ok = dow in spec.weekdays
    if spec.dom_wildcard and spec.dow_wildcard:
        return True
    if spec.dom_wildcard:
        return dow_ok
    if spec.dow_wildcard:
        return dom_ok
    return dom_ok or dow_ok


def _first_wall_minute(moment: datetime) -> datetime:
    """该真实时刻可能覆盖的最早墙钟分钟（跳时可能跨到次日甚至整天）。"""
    wall = moment.replace(tzinfo=None)
    if moment.second or moment.microsecond or wall.year == 1:
        return wall
    previous = (moment.astimezone(UTC) - timedelta(minutes=1)).astimezone(moment.tzinfo)
    return min(wall, previous.replace(tzinfo=None) + timedelta(minutes=1))


def recent_cron_times(
    spec: CronSpec, tz_name: str, since: datetime, through: datetime, *, limit: int
) -> list[datetime]:
    """在 UTC 闭区间内倒序取最新一批。停机再久也不从旧游标展开全部积压。"""
    from universal_agent.scheduler.contracts import resolve_local_time, resolve_timezone

    tz = resolve_timezone(tz_name)
    local = through.astimezone(tz)
    day = local.date()
    first_day = _first_wall_minute(since.astimezone(tz)).date()
    hours = sorted(spec.hours, reverse=True)
    minutes = sorted(spec.minutes, reverse=True)
    times: list[datetime] = []
    while day >= first_day:
        if day.month in spec.months and _day_matches(spec, day):
            for hour in hours:
                for minute in minutes:
                    # 回拨的第二个 01:05 时，第一次 01:59 也已到期；只按 UTC 裁决。
                    if (
                        day == local.date()
                        and not local.fold
                        and (hour, minute) > (local.hour, local.minute)
                    ):
                        continue
                    candidate = resolve_local_time(tz_name, day, hour, minute)
                    if candidate < since:
                        return times
                    # 空洞内多个墙钟分钟可映射到同一个真实时刻。
                    if candidate <= through and (not times or candidate < times[-1]):
                        times.append(candidate)
                        if len(times) == limit:
                            return times
        if day == first_day:
            break
        day -= timedelta(days=1)
    return times


def next_cron_after(
    spec: CronSpec,
    tz_name: str,
    after: datetime,
    *,
    inclusive: bool = False,
    max_years: int = 8,
) -> datetime:
    """计算严格晚于 `after`（`inclusive=True` 时允许等于）的下一次触发时刻（UTC）。"""
    if after.tzinfo is None:
        raise CronError("after 必须是带时区的时间")
    # 延迟导入避免与 contracts 的顶层循环依赖（contracts 顶层 import 本模块）。
    from universal_agent.scheduler.contracts import resolve_local_time, resolve_timezone

    tz = resolve_timezone(tz_name)
    moment = after.astimezone(UTC)
    local = moment.astimezone(tz)
    wall = _first_wall_minute(local) if inclusive else local
    start_date = wall.date()
    start_hour = wall.hour
    start_minute = wall.minute
    hours = sorted(spec.hours)
    minutes = sorted(spec.minutes)
    end_date = start_date + timedelta(days=max(1, max_years) * 366)
    day = start_date
    first_day = True
    while day <= end_date:
        if day.month in spec.months and _day_matches(spec, day):
            for hour in hours:
                for minute in minutes:
                    if first_day:
                        current = (hour, minute)
                        start = (start_hour, start_minute)
                        if inclusive and current < start:
                            continue
                        if not inclusive and current <= start:
                            continue
                    candidate = resolve_local_time(tz_name, day, hour, minute)
                    if inclusive:
                        if candidate >= moment:
                            return candidate
                    elif candidate > moment:
                        return candidate
        first_day = False
        day += timedelta(days=1)
    raise CronError(f"cron 在 {max_years} 年内没有可用触发时刻：{spec.expression}")


__all__ = [
    "CronError",
    "CronSpec",
    "next_cron_after",
    "parse_cron",
    "recent_cron_times",
]
