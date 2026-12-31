"""P2-1：cron 解析、调度契约 CRON 分支与 schedule_* 工具。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.clock import FrozenClock
from universal_agent.scheduler.contracts import (
    MissedPolicy,
    ScheduleDefinition,
    ScheduleKind,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleType,
    TriggerReason,
    initial_next_fire,
    next_future_after,
    plan_due,
    resolve_local_time,
)
from universal_agent.scheduler.cron import CronError, next_cron_after, parse_cron
from universal_agent.scheduler.engine import UnifiedScheduler
from universal_agent.scheduler.store import SchedulerStore
from universal_agent.scheduler.tools import build_schedule_tools
from universal_agent.tool.types import ToolContext, ToolDefinition

BASE = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)  # 周一 00:00 UTC


def _schedule(
    timing: ScheduleTiming, *, timezone: str = "UTC", **overrides: object
) -> ScheduleDefinition:
    data: dict[str, object] = {
        "id": "sch_cron",
        "kind": ScheduleKind.SCHEDULE,
        "timezone": timezone,
        "timing": timing,
        "status": ScheduleStatus.ACTIVE,
        "next_fire_at": None,
        "missed_policy": MissedPolicy.COALESCE,
        "catch_up_limit": 3,
        "missed_grace_seconds": 60.0,
        "version": 1,
        "created_at": BASE,
        "updated_at": BASE,
    }
    data.update(overrides)
    return ScheduleDefinition(**data)  # type: ignore[arg-type]


def _engine(tmp_path: Path, clock: FrozenClock) -> UnifiedScheduler:
    store = SchedulerStore(tmp_path / "schedules.json", tmp_path / "triggers.json", clock=clock)
    return UnifiedScheduler(store, TypedEventBus(), clock=clock, interval_s=9999)


def _ctx(engine: UnifiedScheduler) -> tuple[dict[str, ToolDefinition], ToolContext]:
    async def root(source: str, target: str) -> str | None:
        return "project-A" if source == "s_main" and target in ("s_main", "s_other") else None

    tools = {tool.name: tool for tool in build_schedule_tools()}
    return tools, ToolContext(
        session_id="s_main", turn=0, step=0, services={"scheduler": engine, "schedule_root": root}
    )


# ---------------------------------------------------------------- cron 解析


def test_parse_cron_fields_and_aliases() -> None:
    spec = parse_cron("*/15 9-10 * * 1-5")
    assert sorted(spec.minutes) == [0, 15, 30, 45]
    assert sorted(spec.hours) == [9, 10]
    assert sorted(spec.weekdays) == [1, 2, 3, 4, 5]
    assert spec.dom_wildcard is True and spec.dow_wildcard is False

    alias = parse_cron("0 9 * JAN-MAR MON-FRI")
    assert sorted(alias.months) == [1, 2, 3]
    assert sorted(alias.weekdays) == [1, 2, 3, 4, 5]

    sunday = parse_cron("0 12 * * 7")
    assert sunday.weekdays == frozenset({0})
    wrap = parse_cron("0 9 * * FRI-SUN")
    assert wrap.weekdays == frozenset({0, 5, 6})
    stepped = parse_cron("0-30/10 0 1 * *")
    assert sorted(stepped.minutes) == [0, 10, 20, 30]
    from_base = parse_cron("5/20 * * * *")
    assert sorted(from_base.minutes) == list(range(5, 60, 20))


@pytest.mark.parametrize(
    "expression",
    [
        "0 9 * *",
        "0 9 * * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "* * * 13 *",
        "* * * * 8",
        "*/0 * * * *",
        "1-5/0 * * * *",
        "a * * * *",
        "1,,2 * * * *",
    ],
)
def test_parse_cron_rejects_bad_expressions(expression: str) -> None:
    with pytest.raises(CronError):
        parse_cron(expression)


def test_next_cron_after_basic_and_inclusive() -> None:
    spec = parse_cron("*/15 9-10 * * 1-5")
    fire = next_cron_after(spec, "UTC", BASE)
    assert fire == datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
    assert next_cron_after(spec, "UTC", fire) == datetime(2026, 6, 1, 9, 15, tzinfo=UTC)
    assert next_cron_after(spec, "UTC", fire, inclusive=True) == fire
    # 周一 10:45 之后是周二 09:00
    assert next_cron_after(spec, "UTC", datetime(2026, 6, 1, 10, 45, tzinfo=UTC)) == datetime(
        2026, 6, 2, 9, 0, tzinfo=UTC
    )


def test_next_cron_after_timezone_and_weekday() -> None:
    spec = parse_cron("0 9 * * *")
    # 2026-06-01 00:00 UTC = 上海 08:00 → 当天 09:00 上海 = 01:00 UTC
    assert next_cron_after(spec, "Asia/Shanghai", BASE) == datetime(2026, 6, 1, 1, 0, tzinfo=UTC)
    # 过了 09:00 上海后是次日
    assert next_cron_after(
        spec, "Asia/Shanghai", datetime(2026, 6, 1, 1, 0, tzinfo=UTC)
    ) == datetime(2026, 6, 2, 1, 0, tzinfo=UTC)

    weekday = parse_cron("30 8 * * 1")  # 周一 08:30
    # 周一 00:00 UTC = 上海周一 08:00 → 周一 08:30 上海 = 00:30 UTC
    assert next_cron_after(weekday, "Asia/Shanghai", BASE) == datetime(
        2026, 6, 1, 0, 30, tzinfo=UTC
    )
    # 周一 08:30 上海之后 → 下周一 00:30 UTC
    assert next_cron_after(
        weekday, "Asia/Shanghai", datetime(2026, 6, 1, 0, 30, tzinfo=UTC)
    ) == datetime(2026, 6, 8, 0, 30, tzinfo=UTC)


def test_next_cron_after_impossible_date_raises() -> None:
    with pytest.raises(CronError):
        next_cron_after(parse_cron("0 0 31 2 *"), "UTC", BASE, max_years=2)


def test_cron_day_or_weekday_semantics() -> None:
    # 日=1 且 周=周一：任一匹配即触发（Vixie cron 习惯）
    spec = parse_cron("0 9 1 * 1")
    fire = next_cron_after(spec, "UTC", BASE)
    assert fire == datetime(2026, 6, 1, 9, 0, tzinfo=UTC)


# ---------------------------------------------------------------- 契约 CRON


def test_cron_timing_contract_validation() -> None:
    with pytest.raises(ValidationError):
        ScheduleTiming(type=ScheduleType.CRON)
    with pytest.raises(ValidationError):
        ScheduleTiming(type=ScheduleType.CRON, cron="  ")
    with pytest.raises(ValidationError):
        ScheduleTiming(type=ScheduleType.CRON, cron="* * * * *", hour=8)
    with pytest.raises(ValidationError):
        ScheduleTiming(type=ScheduleType.CRON, cron="bad")
    with pytest.raises(ValidationError):
        ScheduleTiming(type=ScheduleType.DAILY, hour=8, minute=0, cron="* * * * *")

    timing = ScheduleTiming(type=ScheduleType.CRON, cron="  */15  9-10 * * 1-5 ")
    assert timing.cron == "*/15 9-10 * * 1-5"


def test_cron_schedule_initial_and_future_fire() -> None:
    timing = ScheduleTiming(type=ScheduleType.CRON, cron="0 9 * * 1-5")
    schedule = _schedule(timing, timezone="Asia/Shanghai")
    first = initial_next_fire(schedule, now=BASE)
    assert first == datetime(2026, 6, 1, 1, 0, tzinfo=UTC)
    assert next_future_after(schedule, occurrence=first, now=first) == datetime(
        2026, 6, 2, 1, 0, tzinfo=UTC
    )


def test_cron_plan_due_coalesces_missed_occurrences() -> None:
    timing = ScheduleTiming(type=ScheduleType.CRON, cron="*/15 9-10 * * 1-5")
    first = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
    schedule = _schedule(timing, next_fire_at=first, missed_grace_seconds=60.0)
    late = datetime(2026, 6, 1, 11, 0, tzinfo=UTC)
    plan = plan_due(schedule, now=late)
    assert len(plan.occurrences) == 1
    occurrence = plan.occurrences[0]
    assert occurrence.reason is TriggerReason.MISSED_COALESCE
    assert occurrence.missed_count == 8
    assert occurrence.scheduled_for == datetime(2026, 6, 1, 10, 45, tzinfo=UTC)
    assert plan.next_fire_at == datetime(2026, 6, 2, 9, 0, tzinfo=UTC)
    assert plan.complete is False


@pytest.mark.parametrize("policy", list(MissedPolicy))
def test_cron_after_long_outage_keeps_newest_window(policy: MissedPolicy) -> None:
    now = BASE + timedelta(minutes=1500)
    schedule = _schedule(
        ScheduleTiming(type=ScheduleType.CRON, cron="* * * * *"),
        next_fire_at=BASE,
        missed_policy=policy,
        missed_grace_seconds=0,
    )
    plan = plan_due(schedule, now)
    expected = [now]
    if policy is MissedPolicy.CATCH_UP:
        expected = [now - timedelta(minutes=2), now - timedelta(minutes=1), now]
    assert [row.scheduled_for for row in plan.occurrences] == expected
    assert plan.next_fire_at == now + timedelta(minutes=1)


def test_cron_dst_gap_and_fold_are_single_real_instants() -> None:
    gap = datetime(2026, 3, 8, 7, tzinfo=UTC)
    zone = "America/New_York"
    only_gap = _schedule(
        ScheduleTiming(type=ScheduleType.CRON, cron="30 2 * * *"), timezone=zone, next_fire_at=gap
    )
    assert initial_next_fire(only_gap, now=gap) == gap
    assert [t.scheduled_for for t in plan_due(only_gap, gap).occurrences] == [gap]
    several = _schedule(
        ScheduleTiming(type=ScheduleType.CRON, cron="0,30 2,3 * * *"),
        timezone=zone,
        next_fire_at=gap,
        missed_policy=MissedPolicy.CATCH_UP,
    )
    assert [t.scheduled_for for t in plan_due(several, gap).occurrences] == [gap]
    early = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    fold = _schedule(
        ScheduleTiming(type=ScheduleType.CRON, cron="30 1 * * *"), timezone=zone, next_fire_at=early
    )
    plan = plan_due(fold, early + timedelta(minutes=35))
    assert [t.scheduled_for for t in plan.occurrences] == [early]
    assert plan.next_fire_at == datetime(2026, 11, 2, 6, 30, tzinfo=UTC)


def test_cron_cross_date_gap_uses_original_nominal_day() -> None:
    zone = "Pacific/Apia"
    gap = datetime(2011, 12, 30, 10, tzinfo=UTC)
    schedule = _schedule(
        ScheduleTiming(type=ScheduleType.CRON, cron="30 23 30 12 *"),
        timezone=zone,
        next_fire_at=gap,
    )
    assert initial_next_fire(schedule, now=gap - timedelta(minutes=1)) == gap
    assert initial_next_fire(schedule, now=gap) == gap
    plan = plan_due(schedule, gap)
    assert [item.scheduled_for for item in plan.occurrences] == [gap]
    assert plan.next_fire_at == resolve_local_time(zone, gap.date().replace(year=2012), 23, 30)


# ---------------------------------------------------------------- schedule_* 工具


@pytest.mark.asyncio
async def test_schedule_create_once_and_list(tmp_path: Path) -> None:
    clock = FrozenClock(start=BASE)
    engine = _engine(tmp_path, clock)
    tools, ctx = _ctx(engine)

    created = await tools["schedule_create"].handler(
        ctx,
        tools["schedule_create"].args_model(
            name="喝水提醒",
            prompt="提醒我喝水",
            kind="once",
            delay_minutes=5,
        ),
    )
    assert created.is_error is not True
    assert created.value["next_fire_at"] == (BASE + timedelta(minutes=5)).isoformat()
    schedule = engine.get_schedule(created.value["id"])
    assert schedule is not None
    assert schedule.kind is ScheduleKind.SCHEDULE
    assert schedule.timing.type is ScheduleType.ONE_SHOT
    assert schedule.payload["prompt"] == "提醒我喝水"
    assert schedule.payload["session_id"] == "s_main"
    assert tools["schedule_create"].always_confirm
    assert (
        schedule.payload["created_by"] == "s_main"
        and schedule.payload["execution_root"] == "project-A"
    )
    assert schedule.payload["new_session"] is False

    listed = await tools["schedule_list"].handler(ctx, tools["schedule_list"].args_model())
    assert listed.value["count"] == 1
    item = listed.value["schedules"][0]
    assert item["name"] == "喝水提醒"
    assert item["status"] == "active"
    assert "喝水提醒" in listed.content


@pytest.mark.asyncio
async def test_schedule_tools_require_verified_origin_and_bound_target(tmp_path: Path) -> None:
    engine = _engine(tmp_path, FrozenClock(start=BASE))
    tools, ctx = _ctx(engine)
    create = tools["schedule_create"]
    missing = ToolContext(session_id="s_main", turn=0, step=0, services={"scheduler": engine})
    args = {"name": "test", "prompt": "report", "kind": "once", "delay_minutes": 2}
    assert (await create.handler(missing, create.args_model(**args))).is_error
    assert (await create.handler(ctx, create.args_model(**args, session_id="s_unknown"))).is_error
    assert (
        await create.handler(ctx, create.args_model(**args, session_id="s_other", new_session=True))
    ).is_error
    assert not engine.list_schedules()
    made = await create.handler(ctx, create.args_model(**args, execution_root="forged"))
    sid = made.value["id"]
    assert engine.get_schedule(sid).payload["execution_root"] == "project-A"
    other = ToolContext(session_id="s_other", turn=0, step=0, services=ctx.services)
    for bad in (other, missing):
        listing = tools["schedule_list"]
        assert (await listing.handler(bad, listing.args_model())).value["count"] == 0
        toggle = tools["schedule_toggle"]
        assert (await toggle.handler(bad, toggle.args_model(id=sid, enabled=False))).is_error
        delete = tools["schedule_delete"]
        assert (await delete.handler(bad, delete.args_model(id=sid))).is_error
    assert engine.get_schedule(sid).status is ScheduleStatus.ACTIVE


@pytest.mark.asyncio
async def test_schedule_create_cron_and_interval(tmp_path: Path) -> None:
    clock = FrozenClock(start=BASE)
    engine = _engine(tmp_path, clock)
    tools, ctx = _ctx(engine)

    cron = await tools["schedule_create"].handler(
        ctx,
        tools["schedule_create"].args_model(
            name="工作日早报",
            prompt="生成早报",
            kind="cron",
            cron="0 9 * * 1-5",
            timezone="Asia/Shanghai",
            new_session=True,
            max_runs=3,
        ),
    )
    assert cron.is_error is not True
    cron_schedule = engine.get_schedule(cron.value["id"])
    assert cron_schedule is not None
    assert cron_schedule.timing.type is ScheduleType.CRON
    assert cron_schedule.timing.cron == "0 9 * * 1-5"
    assert cron_schedule.timezone == "Asia/Shanghai"
    assert cron_schedule.next_fire_at == datetime(2026, 6, 1, 1, 0, tzinfo=UTC)
    assert cron_schedule.payload["new_session"] is True
    assert cron_schedule.payload["max_runs"] == 3

    interval = await tools["schedule_create"].handler(
        ctx,
        tools["schedule_create"].args_model(
            name="轮询",
            prompt="检查状态",
            kind="interval",
            interval_minutes=10,
            session_id="s_other",
        ),
    )
    assert interval.is_error is not True
    interval_schedule = engine.get_schedule(interval.value["id"])
    assert interval_schedule is not None
    assert interval_schedule.timing.type is ScheduleType.FIXED_INTERVAL
    assert interval_schedule.timing.interval_seconds == 600.0
    assert interval_schedule.next_fire_at == BASE + timedelta(minutes=10)
    assert interval_schedule.payload["session_id"] == "s_other"

    listed = await tools["schedule_list"].handler(ctx, tools["schedule_list"].args_model())
    assert listed.value["count"] == 2


@pytest.mark.asyncio
async def test_schedule_create_validation_errors(tmp_path: Path) -> None:
    clock = FrozenClock(start=BASE)
    engine = _engine(tmp_path, clock)
    tools, ctx = _ctx(engine)
    args_model = tools["schedule_create"].args_model

    cases = [
        dict(name="a", prompt="p", kind="once"),
        dict(name="a", prompt="p", kind="once", at="2026-06-01T09:00:00Z", delay_minutes=5),
        dict(name="a", prompt="p", kind="once", delay_minutes=-1),
        dict(name="a", prompt="p", kind="once", at="not-a-date"),
        dict(name="a", prompt="p", kind="interval"),
        dict(name="a", prompt="p", kind="interval", interval_minutes=0),
        dict(name="a", prompt="p", kind="cron"),
        dict(name="a", prompt="p", kind="cron", cron="bad cron"),
        dict(name="a", prompt="p", kind="cron", cron="* * * * *", timezone="Mars/Base"),
        dict(name="a", prompt="p", kind="cron", cron="* * * * *", max_runs=0),
    ]
    for kwargs in cases:
        outcome = await tools["schedule_create"].handler(ctx, args_model(**kwargs))
        assert outcome.is_error is True, kwargs

    assert engine.list_schedules(kind=ScheduleKind.SCHEDULE) == []


@pytest.mark.asyncio
async def test_schedule_toggle_and_delete(tmp_path: Path) -> None:
    clock = FrozenClock(start=BASE)
    engine = _engine(tmp_path, clock)
    tools, ctx = _ctx(engine)
    created = await tools["schedule_create"].handler(
        ctx,
        tools["schedule_create"].args_model(
            name="任务", prompt="运行", kind="interval", interval_minutes=30
        ),
    )
    sid = created.value["id"]

    paused = await tools["schedule_toggle"].handler(
        ctx, tools["schedule_toggle"].args_model(id=sid, enabled=False)
    )
    assert paused.is_error is not True
    assert paused.value["status"] == "paused"
    again = await tools["schedule_toggle"].handler(
        ctx, tools["schedule_toggle"].args_model(id=sid, enabled=False)
    )
    assert again.is_error is not True
    assert again.value["status"] == "paused"

    default_list = await tools["schedule_list"].handler(ctx, tools["schedule_list"].args_model())
    assert default_list.value["count"] == 0
    all_list = await tools["schedule_list"].handler(
        ctx, tools["schedule_list"].args_model(include_inactive=True)
    )
    assert all_list.value["count"] == 1
    assert all_list.value["schedules"][0]["status"] == "paused"

    resumed = await tools["schedule_toggle"].handler(
        ctx, tools["schedule_toggle"].args_model(id=sid, enabled=True)
    )
    assert resumed.value["status"] == "active"

    deleted = await tools["schedule_delete"].handler(
        ctx, tools["schedule_delete"].args_model(id=sid)
    )
    assert deleted.is_error is not True
    assert deleted.value["deleted"] is True
    again_deleted = await tools["schedule_delete"].handler(
        ctx, tools["schedule_delete"].args_model(id=sid)
    )
    assert again_deleted.is_error is not True
    assert again_deleted.value["deleted"] is True

    unknown_toggle = await tools["schedule_toggle"].handler(
        ctx, tools["schedule_toggle"].args_model(id="sch_missing", enabled=True)
    )
    assert unknown_toggle.is_error is True
    unknown_delete = await tools["schedule_delete"].handler(
        ctx, tools["schedule_delete"].args_model(id="sch_missing")
    )
    assert unknown_delete.is_error is True


@pytest.mark.asyncio
async def test_schedule_list_ignores_other_kinds(tmp_path: Path) -> None:
    clock = FrozenClock(start=BASE)
    engine = _engine(tmp_path, clock)
    engine.create_schedule(
        kind=ScheduleKind.REMINDER,
        timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=BASE + timedelta(minutes=1)),
        payload={"text": "提醒"},
    )
    tools, ctx = _ctx(engine)
    listed = await tools["schedule_list"].handler(ctx, tools["schedule_list"].args_model())
    assert listed.value["count"] == 0
    # 提醒也不能被 schedule_delete 删掉
    outcome = await tools["schedule_delete"].handler(
        ctx, tools["schedule_delete"].args_model(id="sch_missing")
    )
    assert outcome.is_error is True
