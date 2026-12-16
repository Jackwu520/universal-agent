"""统一调度契约与时间计算（UA-2 TASK-03：T03-03 / T03-10 / T03-13 的可控时钟单测）。

全部是纯数据/纯时间计算，不碰磁盘、不碰事件循环。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from pydantic import ValidationError

from universal_agent.platform.infrastructure.scheduler.contracts import (
    MissedPolicy,
    ScheduleDefinition,
    ScheduleKind,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleType,
    TriggerReason,
    TriggerRecord,
    TriggerStatus,
    dedupe_key_for,
    initial_next_fire,
    next_future_after,
    plan_due,
    resolve_local_time,
    resolve_timezone,
    to_utc,
    trigger_id_for,
)

BASE = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)


def _schedule(
    timing: ScheduleTiming,
    *,
    timezone: str = "UTC",
    next_fire_at: datetime | None = None,
    missed_policy: MissedPolicy = MissedPolicy.COALESCE,
    catch_up_limit: int = 3,
    missed_grace_seconds: float = 60.0,
    version: int = 1,
    kind: ScheduleKind = ScheduleKind.TASK,
    sid: str = "sch_test",
) -> ScheduleDefinition:
    return ScheduleDefinition(
        id=sid,
        kind=kind,
        timezone=timezone,
        timing=timing,
        status=ScheduleStatus.ACTIVE,
        next_fire_at=next_fire_at,
        missed_policy=missed_policy,
        catch_up_limit=catch_up_limit,
        missed_grace_seconds=missed_grace_seconds,
        version=version,
        created_at=BASE,
        updated_at=BASE,
    )


# ---------------------------------------------------------------- 基础校验


def test_timing_is_strict_per_type() -> None:
    with pytest.raises(ValidationError):
        ScheduleTiming(type=ScheduleType.ONE_SHOT)
    with pytest.raises(ValidationError):
        ScheduleTiming(
            type=ScheduleType.ONE_SHOT,
            run_at=BASE,
            interval_seconds=10.0,
        )
    for bad in (0.0, -1.0, float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            ScheduleTiming(
                type=ScheduleType.FIXED_INTERVAL,
                first_fire_at=BASE,
                interval_seconds=bad,
            )
    with pytest.raises(ValidationError):
        ScheduleTiming(type=ScheduleType.DAILY, hour=24, minute=0)
    with pytest.raises(ValidationError):
        ScheduleTiming(type=ScheduleType.DAILY, hour=8, minute=0, weekdays=(1,))
    with pytest.raises(ValidationError):
        ScheduleTiming(type=ScheduleType.WEEKLY, hour=8, minute=0)
    with pytest.raises(ValidationError):
        ScheduleTiming(type=ScheduleType.WEEKLY, hour=8, minute=0, weekdays=(0,))
    with pytest.raises(ValidationError):
        ScheduleTiming(type=ScheduleType.WEEKLY, hour=8, minute=0, weekdays=(8,))


def test_weekly_weekdays_are_sorted_and_deduplicated() -> None:
    timing = ScheduleTiming(
        type=ScheduleType.WEEKLY,
        hour=9,
        minute=0,
        weekdays=(5, 1, 5, 3),
    )
    assert timing.weekdays == (1, 3, 5)


def test_naive_datetime_rejected_and_utc_normalized() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        to_utc(datetime(2026, 1, 1, 8, 0))
    with pytest.raises(ValidationError):
        ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=datetime(2026, 1, 1, 8, 0))
    shanghai = datetime(2026, 6, 1, 8, 0, tzinfo=resolve_timezone("Asia/Shanghai"))
    timing = ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=shanghai)
    assert timing.run_at == datetime(2026, 6, 1, 0, 0, tzinfo=UTC)


def test_unknown_timezone_rejected() -> None:
    with pytest.raises(ValueError, match="unknown timezone"):
        resolve_timezone("Mars/Olympus")
    timing = ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=BASE)
    with pytest.raises(ValidationError):
        _schedule(timing, timezone="Mars/Olympus")


def test_trigger_record_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        TriggerRecord.model_validate(
            {
                "id": "trg_1",
                "dedupe_key": "k",
                "schedule_id": "s",
                "schedule_version": 1,
                "schedule_kind": "task",
                "scheduled_for": BASE.isoformat(),
                "fired_at": BASE.isoformat(),
                "unexpected": True,
            }
        )


def test_dedupe_and_trigger_id_are_stable_and_distinguishing() -> None:
    t1 = BASE + timedelta(minutes=1)
    t2 = BASE + timedelta(minutes=2)
    k1 = dedupe_key_for("sch_x", 1, t1)
    assert k1 == dedupe_key_for("sch_x", 1, t1)
    assert trigger_id_for("sch_x", 1, t1) == trigger_id_for("sch_x", 1, t1)
    assert trigger_id_for("sch_x", 1, t1).startswith("trg_")
    assert len(trigger_id_for("sch_x", 1, t1)) == len("trg_") + 16
    assert len({k1, dedupe_key_for("sch_x", 2, t1), dedupe_key_for("sch_x", 1, t2)}) == 3
    assert len({trigger_id_for("sch_x", 1, t1), trigger_id_for("sch_y", 1, t1)}) == 2
    assert len({trigger_id_for("sch_x", 1, t1), trigger_id_for("sch_x", 2, t1)}) == 2
    # 同一时刻以不同时区表示仍归一成同一个去重键（UTC 存储）
    shanghai = t1.astimezone(resolve_timezone("Asia/Shanghai"))
    assert dedupe_key_for("sch_x", 1, shanghai) == k1


# ---------------------------------------------------------------- 一次性 / 固定间隔


def test_one_shot_fires_exactly_once_and_completes() -> None:
    run_at = BASE + timedelta(minutes=1)
    timing = ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=run_at)
    sched = _schedule(timing, next_fire_at=run_at, missed_policy=MissedPolicy.SKIP)
    assert initial_next_fire(sched, now=BASE) == run_at

    before = plan_due(sched, now=BASE)
    assert before.occurrences == ()
    assert before.next_fire_at == run_at

    due = plan_due(sched, now=run_at + timedelta(seconds=5))
    assert len(due.occurrences) == 1
    assert due.occurrences[0].scheduled_for == run_at
    assert due.occurrences[0].reason is TriggerReason.SCHEDULED
    assert due.complete is True
    assert due.next_fire_at is None
    assert next_future_after(sched, occurrence=run_at, now=run_at) is None


def test_one_shot_skipped_when_late_and_skip_policy() -> None:
    run_at = BASE + timedelta(minutes=1)
    sched = _schedule(
        ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=run_at),
        next_fire_at=run_at,
        missed_policy=MissedPolicy.SKIP,
    )
    plan = plan_due(sched, now=run_at + timedelta(minutes=5))
    assert plan.occurrences == ()
    assert plan.complete is True
    assert plan.skipped == 1


def test_one_shot_late_coalesce_or_catch_up_records_missed_reason() -> None:
    run_at = BASE + timedelta(minutes=1)
    late = run_at + timedelta(minutes=5)
    timing = ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=run_at)
    for policy, reason in (
        (MissedPolicy.COALESCE, TriggerReason.MISSED_COALESCE),
        (MissedPolicy.CATCH_UP, TriggerReason.MISSED_CATCH_UP),
    ):
        plan = plan_due(_schedule(timing, next_fire_at=run_at, missed_policy=policy), now=late)
        assert len(plan.occurrences) == 1
        assert plan.occurrences[0].scheduled_for == run_at
        assert plan.occurrences[0].reason is reason
        assert plan.occurrences[0].missed_count == 1
        assert plan.complete is True


def test_fixed_interval_advances_by_elapsed_utc_duration() -> None:
    first = BASE + timedelta(minutes=1)
    timing = ScheduleTiming(
        type=ScheduleType.FIXED_INTERVAL,
        first_fire_at=first,
        interval_seconds=600.0,
    )
    sched = _schedule(timing)
    assert initial_next_fire(sched, now=BASE) == first
    assert next_future_after(sched, occurrence=first, now=first) == first + timedelta(minutes=10)
    # 轮询晚了 90 秒：下一次仍从原定时刻推进，不随之漂移
    assert next_future_after(
        sched, occurrence=first, now=first + timedelta(seconds=90)
    ) == first + timedelta(minutes=10)
    # 晚了 25 分钟：严格晚于 now
    assert next_future_after(
        sched, occurrence=first, now=first + timedelta(minutes=25)
    ) == first + timedelta(minutes=30)


# ---------------------------------------------------------------- 本地每日 / 每周 + 时区 / DST


def test_daily_local_time_cross_day_and_timezone() -> None:
    # 上海 2026-06-01 00:30 CST = 2026-05-31 16:30 UTC
    now = datetime(2026, 5, 31, 15, 0, tzinfo=UTC)  # 上海 2026-05-31 23:00
    timing = ScheduleTiming(type=ScheduleType.DAILY, hour=0, minute=30)
    sched = _schedule(timing, timezone="Asia/Shanghai")
    assert initial_next_fire(sched, now=now) == datetime(2026, 5, 31, 16, 30, tzinfo=UTC)
    nxt = next_future_after(
        sched,
        occurrence=datetime(2026, 5, 31, 16, 30, tzinfo=UTC),
        now=datetime(2026, 5, 31, 16, 30, tzinfo=UTC),
    )
    assert nxt == datetime(2026, 6, 1, 16, 30, tzinfo=UTC)


def test_daily_local_time_is_wall_clock_not_fixed_24h() -> None:
    # 美东 2026-03-08 02:00 进入夏令时（EST UTC-5 → EDT UTC-4）
    shanghai_8am = datetime(2026, 3, 7, 8, 0, tzinfo=resolve_timezone("America/New_York"))
    assert shanghai_8am.astimezone(UTC) == datetime(2026, 3, 7, 13, 0, tzinfo=UTC)

    daily = _schedule(
        ScheduleTiming(type=ScheduleType.DAILY, hour=8, minute=0),
        timezone="America/New_York",
    )
    fixed = _schedule(
        ScheduleTiming(
            type=ScheduleType.FIXED_INTERVAL,
            first_fire_at=shanghai_8am.astimezone(UTC),
            interval_seconds=24 * 3600,
        ),
        timezone="America/New_York",
    )
    daily_next = next_future_after(
        daily, occurrence=shanghai_8am.astimezone(UTC), now=shanghai_8am.astimezone(UTC)
    )
    fixed_next = next_future_after(
        fixed, occurrence=shanghai_8am.astimezone(UTC), now=shanghai_8am.astimezone(UTC)
    )
    assert daily_next == datetime(2026, 3, 8, 12, 0, tzinfo=UTC)  # 仍是当地 08:00 EDT
    assert daily_next.astimezone(resolve_timezone("America/New_York")).hour == 8
    assert fixed_next == datetime(2026, 3, 8, 13, 0, tzinfo=UTC)  # 固定 24h 后是当地 09:00
    assert fixed_next.astimezone(resolve_timezone("America/New_York")).hour == 9
    assert daily_next != fixed_next


def test_dst_spring_forward_gap_is_shifted_to_first_valid_minute() -> None:
    # 美东 2026-03-08 02:30 不存在（02:00 直接跳到 03:00）
    resolved = resolve_local_time("America/New_York", date(2026, 3, 8), 2, 30)
    assert resolved == datetime(2026, 3, 8, 7, 0, tzinfo=UTC)  # 03:00 EDT
    local = resolved.astimezone(resolve_timezone("America/New_York"))
    assert (local.hour, local.minute) == (3, 0)


def test_dst_fall_back_ambiguous_time_takes_earlier_fold() -> None:
    # 美东 2026-11-01 01:30 出现两次：先 EDT(UTC-4) 后 EST(UTC-5)
    resolved = resolve_local_time("America/New_York", date(2026, 11, 1), 1, 30)
    assert resolved == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    local = resolved.astimezone(resolve_timezone("America/New_York"))
    assert (local.hour, local.minute) == (1, 30)
    assert local.fold == 0


def test_daily_schedule_across_dst_gap() -> None:
    timing = ScheduleTiming(type=ScheduleType.DAILY, hour=2, minute=30)
    sched = _schedule(timing, timezone="America/New_York")
    now = datetime(2026, 3, 7, 8, 0, tzinfo=UTC)  # 当地 03:00 EST，02:30 已过
    first = initial_next_fire(sched, now=now)
    assert first == datetime(2026, 3, 8, 7, 0, tzinfo=UTC)
    plan = plan_due(sched.model_copy(update={"next_fire_at": first}), now=first)
    assert len(plan.occurrences) == 1
    assert plan.occurrences[0].scheduled_for == first
    assert plan.next_fire_at == datetime(2026, 3, 9, 6, 30, tzinfo=UTC)  # 当地 02:30 EDT


def test_weekly_multiple_weekdays_local_time() -> None:
    # 2026-06-03 是周三
    assert date(2026, 6, 3).isoweekday() == 3
    now = datetime(2026, 6, 3, 0, 30, tzinfo=UTC)  # 上海周三 08:30
    timing = ScheduleTiming(type=ScheduleType.WEEKLY, hour=9, minute=0, weekdays=(5, 1, 3))
    sched = _schedule(timing, timezone="Asia/Shanghai")
    first = initial_next_fire(sched, now=now)
    assert first == datetime(2026, 6, 3, 1, 0, tzinfo=UTC)  # 周三 09:00 CST
    second = next_future_after(sched, occurrence=first, now=first)
    assert second == datetime(2026, 6, 5, 1, 0, tzinfo=UTC)  # 周五 09:00 CST
    third = next_future_after(sched, occurrence=second, now=second)
    assert third == datetime(2026, 6, 8, 1, 0, tzinfo=UTC)  # 下周一 09:00 CST


# ---------------------------------------------------------------- 错过策略


def _fixed(
    *,
    policy: MissedPolicy,
    catch_up_limit: int = 3,
    grace: float = 60.0,
) -> ScheduleDefinition:
    first = BASE + timedelta(minutes=1)
    return _schedule(
        ScheduleTiming(
            type=ScheduleType.FIXED_INTERVAL,
            first_fire_at=first,
            interval_seconds=600.0,
        ),
        next_fire_at=first,
        missed_policy=policy,
        catch_up_limit=catch_up_limit,
        missed_grace_seconds=grace,
    )


def test_missed_skip_drops_backlog_and_advances_to_future() -> None:
    sched = _fixed(policy=MissedPolicy.SKIP)
    # 首次 06-01 00:01 UTC，每 10 分钟；now = 00:36（错过 00:01/00:11/00:21/00:31）
    now = BASE + timedelta(minutes=36)
    plan = plan_due(sched, now=now)
    assert plan.occurrences == ()
    assert plan.skipped == 4
    assert plan.next_fire_at == BASE + timedelta(minutes=41)
    assert plan.next_fire_at is not None and plan.next_fire_at > now


def test_missed_coalesce_merges_to_latest_one_with_count() -> None:
    sched = _fixed(policy=MissedPolicy.COALESCE)
    now = BASE + timedelta(minutes=36)
    plan = plan_due(sched, now=now)
    assert len(plan.occurrences) == 1
    occ = plan.occurrences[0]
    assert occ.scheduled_for == BASE + timedelta(minutes=31)
    assert occ.reason is TriggerReason.MISSED_COALESCE
    assert occ.missed_count == 4
    assert plan.skipped == 3
    assert plan.next_fire_at == BASE + timedelta(minutes=41)


def test_missed_catch_up_is_bounded_by_limit() -> None:
    sched = _fixed(policy=MissedPolicy.CATCH_UP, catch_up_limit=2)
    now = BASE + timedelta(minutes=36)
    plan = plan_due(sched, now=now)
    assert [o.scheduled_for for o in plan.occurrences] == [
        BASE + timedelta(minutes=21),
        BASE + timedelta(minutes=31),
    ]
    assert all(o.reason is TriggerReason.MISSED_CATCH_UP for o in plan.occurrences)
    assert plan.skipped == 2
    assert plan.next_fire_at == BASE + timedelta(minutes=41)


def test_within_grace_is_scheduled_not_missed() -> None:
    sched = _fixed(policy=MissedPolicy.COALESCE, grace=60.0)
    now = BASE + timedelta(minutes=1, seconds=45)  # 晚了 45s ≤ grace
    plan = plan_due(sched, now=now)
    assert len(plan.occurrences) == 1
    occ = plan.occurrences[0]
    assert occ.scheduled_for == BASE + timedelta(minutes=1)
    assert occ.reason is TriggerReason.SCHEDULED
    assert occ.missed_count == 0


def test_missed_daily_coalesce_counts_local_occurrences() -> None:
    # 每日上海 08:00；首次 2026-06-01 00:00 UTC；now = 2026-06-04 12:00 UTC（当地 20:00）
    timing = ScheduleTiming(type=ScheduleType.DAILY, hour=8, minute=0)
    sched = _schedule(
        timing,
        timezone="Asia/Shanghai",
        next_fire_at=datetime(2026, 6, 1, 0, 0, tzinfo=UTC),
        missed_policy=MissedPolicy.COALESCE,
    )
    plan = plan_due(sched, now=datetime(2026, 6, 4, 12, 0, tzinfo=UTC))
    assert len(plan.occurrences) == 1
    occ = plan.occurrences[0]
    assert occ.scheduled_for == datetime(2026, 6, 4, 0, 0, tzinfo=UTC)
    assert occ.missed_count == 4
    assert occ.reason is TriggerReason.MISSED_COALESCE
    assert plan.next_fire_at == datetime(2026, 6, 5, 0, 0, tzinfo=UTC)


def test_missed_weekly_catch_up_counts_only_selected_weekdays() -> None:
    # 每周一/三/五 上海 09:00；首次 2026-06-01（周一）；now = 2026-06-08（周一）10:00 上海
    timing = ScheduleTiming(type=ScheduleType.WEEKLY, hour=9, minute=0, weekdays=(1, 3, 5))
    sched = _schedule(
        timing,
        timezone="Asia/Shanghai",
        next_fire_at=datetime(2026, 6, 1, 1, 0, tzinfo=UTC),
        missed_policy=MissedPolicy.CATCH_UP,
        catch_up_limit=3,
    )
    now = datetime(2026, 6, 8, 2, 0, tzinfo=UTC)  # 上海 2026-06-08 10:00（周一 09:00 已过）
    plan = plan_due(sched, now=now)
    # 到期窗口：6/1 周一、6/3 周三、6/5 周五、6/8 周一 = 4 个；CATCH_UP 取最近 3 个
    assert [o.scheduled_for for o in plan.occurrences] == [
        datetime(2026, 6, 3, 1, 0, tzinfo=UTC),
        datetime(2026, 6, 5, 1, 0, tzinfo=UTC),
        datetime(2026, 6, 8, 1, 0, tzinfo=UTC),
    ]
    assert plan.skipped == 1
    assert plan.next_fire_at == datetime(2026, 6, 10, 1, 0, tzinfo=UTC)  # 周三 09:00 CST


def test_plan_due_not_due_yet_returns_empty() -> None:
    sched = _fixed(policy=MissedPolicy.COALESCE)
    plan = plan_due(sched, now=BASE)
    assert plan.occurrences == ()
    assert plan.next_fire_at == sched.next_fire_at
    assert plan.complete is False


def test_trigger_status_terminal_membership() -> None:
    assert TriggerStatus.PENDING not in {TriggerStatus.PROCESSED}
    assert {TriggerStatus.PROCESSED, TriggerStatus.SKIPPED} <= {
        TriggerStatus.PROCESSED,
        TriggerStatus.SKIPPED,
        TriggerStatus.CANCELLED,
        TriggerStatus.FAILED,
    }
