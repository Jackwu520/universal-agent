"""统一调度引擎集成测试（UA-2 TASK-03：T03-01..T03-11 / T03-13 / T03-15）。

全部用 FrozenClock 控制时间，不靠真实 sleep；重启通过新建 store/engine 实例模拟。
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from fakes.fake_llm import FakeLlm
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.bootstrap.lifecycle import (
    LifecycleState,
    RuntimeLifecycle,
    ServicePhase,
)
from universal_agent.platform.configuration.config import Settings
from universal_agent.platform.infrastructure.scheduler.contracts import (
    EVENT_NOTICE,
    MissedPolicy,
    ReminderNotice,
    ScheduleDefinition,
    ScheduleKind,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleType,
    TriggerReason,
    TriggerRecord,
    TriggerStatus,
    build_trigger_record,
    dedupe_key_for,
    trigger_id_for,
)
from universal_agent.platform.infrastructure.scheduler.engine import UnifiedScheduler
from universal_agent.platform.infrastructure.scheduler.reminders import (
    ReminderScheduler,
    ReminderStore,
)
from universal_agent.platform.infrastructure.scheduler.store import (
    SchedulerStateError,
    SchedulerStore,
)
from universal_agent.security.policy.permission import PermissionMode

START = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)


def _paths(root: Path) -> tuple[Path, Path]:
    base = root / "scheduler"
    return base / "schedules.json", base / "triggers.json"


def _build(
    root: Path,
    clock: FrozenClock,
    *,
    bus: TypedEventBus | None = None,
    consumers: dict[ScheduleKind, Any] | None = None,
    fault_hook: Any = None,
) -> tuple[UnifiedScheduler, SchedulerStore, TypedEventBus, list[ReminderNotice]]:
    schedules, triggers = _paths(root)
    store = SchedulerStore(schedules, triggers, clock=clock)
    bus = bus or TypedEventBus()
    notices: list[ReminderNotice] = []

    async def capture(payload: object) -> None:
        assert isinstance(payload, ReminderNotice)
        notices.append(payload)

    bus.on(EVENT_NOTICE, capture)
    engine = UnifiedScheduler(
        store,
        bus,
        clock=clock,
        interval_s=9999,
        consumers=consumers,
        fault_hook=fault_hook,
    )
    return engine, store, bus, notices


def _one_shot(at: datetime) -> ScheduleTiming:
    return ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=at)


def _fixed(first: datetime, seconds: float) -> ScheduleTiming:
    return ScheduleTiming(
        type=ScheduleType.FIXED_INTERVAL,
        first_fire_at=first,
        interval_seconds=seconds,
    )


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _read_json(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw, list)
    return raw


# ---------------------------------------------------------------- T03-01


async def test_t03_01_reminder_fires_with_zero_model_calls(tmp_path: Path) -> None:
    data = tmp_path / ".ua"
    settings = Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
        scheduler_poll_s=9999.0,
        scheduler_max_history=50,
        scheduler_max_pending=10,
    )
    registry = LlmRegistry()
    fake = FakeLlm([])
    registry.register(fake, name="fake", make_default=ModelSelection(provider="fake", model="m"))
    clock = FrozenClock(start=START)
    runtime = await Runtime.create(settings, llm=registry, clock=clock)
    assert runtime.scheduler is not None
    assert runtime.reminders is not None

    notices: list[ReminderNotice] = []

    async def capture(payload: object) -> None:
        assert isinstance(payload, ReminderNotice)
        notices.append(payload)

    runtime.notice_bus.on(EVENT_NOTICE, capture)
    created = runtime.reminders.store.create("喝水", due_at=START + timedelta(minutes=1))

    await runtime.lifecycle.start()
    clock.advance(60)
    await runtime.reminders.tick()

    assert [n.text for n in notices] == ["喝水"]
    assert notices[0].reminder_id == created.id
    assert notices[0].trigger_id is not None
    triggers = runtime.reminders.list_triggers(kind=ScheduleKind.REMINDER)
    assert len(triggers) == 1
    assert triggers[0].status is TriggerStatus.PROCESSED
    assert fake.calls == 0, "普通提醒触发不得调用模型"
    assert runtime.reminders._task is not None
    await runtime.close()
    assert runtime.lifecycle.state is LifecycleState.STOPPED
    assert runtime.reminders._task is None


async def test_t03_01_concurrent_ticks_do_not_double_dispatch(tmp_path: Path) -> None:
    """后台循环 tick 与显式 tick 并发时，同一触发实例只生成一条记录、只派发一次。"""
    clock = FrozenClock(start=START)
    engine, store, _bus, notices = _build(tmp_path, clock)
    engine.create_schedule(
        kind=ScheduleKind.REMINDER,
        timing=_one_shot(START + timedelta(minutes=1)),
        payload={"text": "并发只响一次"},
    )
    clock.advance(60)
    results = await asyncio.gather(engine.tick(), engine.tick(), engine.tick())
    assert sum(results) == 1, f"并发扫描只应新落盘 1 条触发记录，实际 {results}"
    assert [n.text for n in notices] == ["并发只响一次"]
    triggers = store.list_triggers()
    assert len(triggers) == 1
    assert triggers[0].status is TriggerStatus.PROCESSED


# ---------------------------------------------------------------- T03-02


async def test_t03_02_fixed_interval_schedule(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    engine, store, _bus, notices = _build(tmp_path, clock)
    first = START + timedelta(minutes=1)
    sched = engine.create_schedule(
        kind=ScheduleKind.REMINDER,
        timing=_fixed(first, 600.0),
        payload={"text": "周期"},
    )
    assert sched.next_fire_at == first

    assert await engine.tick() == 0
    clock.advance(60)
    assert await engine.tick() == 1
    assert notices[0].scheduled_for == first
    assert notices[0].fired_at == first
    assert notices[0].next_due_at == first + timedelta(minutes=10)
    updated = engine.get_schedule(sched.id)
    assert updated is not None
    assert updated.next_fire_at == first + timedelta(minutes=10)
    assert updated.fire_count == 1

    clock.advance(600)
    assert await engine.tick() == 1
    assert notices[1].fire_count == 2
    assert notices[1].scheduled_for == first + timedelta(minutes=10)
    assert engine.get_schedule(sched.id).fire_count == 2  # type: ignore[union-attr]

    # 同一时刻重复扫描不重复触发
    assert await engine.tick() == 0
    assert len(store.list_triggers(schedule_id=sched.id)) == 2


# ---------------------------------------------------------------- T03-03


async def test_t03_03_daily_and_weekly_schedules_with_timezone(tmp_path: Path) -> None:
    # 每日：上海 08:00；now = 2026-06-01 08:30 CST (00:30 UTC)
    daily_root = tmp_path / "daily"
    clock = FrozenClock(start=datetime(2026, 6, 1, 0, 30, tzinfo=UTC))
    engine, _store, _bus, notices = _build(daily_root, clock)
    daily = engine.create_schedule(
        kind=ScheduleKind.REMINDER,
        timing=ScheduleTiming(type=ScheduleType.DAILY, hour=8, minute=0),
        timezone="Asia/Shanghai",
        payload={"text": "早报"},
    )
    expected_first = datetime(2026, 6, 2, 0, 0, tzinfo=UTC)
    assert daily.next_fire_at == expected_first
    assert await engine.tick() == 0
    clock.advance((expected_first - clock.now()).total_seconds())
    assert await engine.tick() == 1
    assert notices[0].scheduled_for == expected_first
    assert notices[0].next_due_at == datetime(2026, 6, 3, 0, 0, tzinfo=UTC)
    assert engine.get_schedule(daily.id).next_fire_at == datetime(  # type: ignore[union-attr]
        2026, 6, 3, 0, 0, tzinfo=UTC
    )

    # 每周：周一/三/五 上海 09:00；now = 2026-06-03 08:30 CST (周三)
    weekly_root = tmp_path / "weekly"
    clock2 = FrozenClock(start=datetime(2026, 6, 3, 0, 30, tzinfo=UTC))
    engine2, _store2, _bus2, _notices2 = _build(weekly_root, clock2)
    weekly = engine2.create_schedule(
        kind=ScheduleKind.HEARTBEAT,
        timing=ScheduleTiming(
            type=ScheduleType.WEEKLY,
            hour=9,
            minute=0,
            weekdays=(1, 3, 5),
        ),
        timezone="Asia/Shanghai",
        payload={"check": "status"},
    )
    wed = datetime(2026, 6, 3, 1, 0, tzinfo=UTC)
    fri = datetime(2026, 6, 5, 1, 0, tzinfo=UTC)
    mon = datetime(2026, 6, 8, 1, 0, tzinfo=UTC)
    assert weekly.next_fire_at == wed
    clock2.advance((wed - clock2.now()).total_seconds())
    assert await engine2.tick() == 1
    assert engine2.get_schedule(weekly.id).next_fire_at == fri  # type: ignore[union-attr]
    clock2.advance((fri - clock2.now()).total_seconds())
    assert await engine2.tick() == 1
    assert engine2.get_schedule(weekly.id).next_fire_at == mon  # type: ignore[union-attr]
    triggers = engine2.list_triggers(schedule_id=weekly.id)
    assert [t.scheduled_for for t in triggers] == [wed, fri]
    assert all(t.schedule_kind is ScheduleKind.HEARTBEAT for t in triggers)
    assert all(t.status is TriggerStatus.PENDING for t in triggers)


# ---------------------------------------------------------------- T03-04


async def test_t03_04_three_kinds_share_one_scheduler_and_store(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    engine, store, _bus, notices = _build(tmp_path, clock)
    due = START + timedelta(minutes=1)

    reminder = engine.create_schedule(
        kind=ScheduleKind.REMINDER,
        timing=_one_shot(due),
        payload={"text": "统一提醒"},
    )
    task = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_one_shot(due),
        payload={"objective": "未来任务"},
    )
    heartbeat = engine.create_schedule(
        kind=ScheduleKind.HEARTBEAT,
        timing=_fixed(due, 3600.0),
        payload={"check": "periodic"},
    )

    assert len(store.list_schedules()) == 3
    schedules_raw = _read_json(tmp_path / "scheduler" / "schedules.json")
    assert {item["kind"] for item in schedules_raw} == {"reminder", "task", "heartbeat"}

    clock.advance(60)
    created = await engine.tick()
    assert created == 3, "三类对象在同一轮 tick 中由同一引擎推进"
    assert [n.text for n in notices] == ["统一提醒"]

    by_kind = {t.schedule_kind: t for t in store.list_triggers()}
    assert set(by_kind) == {
        ScheduleKind.REMINDER,
        ScheduleKind.TASK,
        ScheduleKind.HEARTBEAT,
    }
    assert by_kind[ScheduleKind.REMINDER].status is TriggerStatus.PROCESSED
    assert by_kind[ScheduleKind.TASK].status is TriggerStatus.PENDING
    assert by_kind[ScheduleKind.TASK].payload == {"objective": "未来任务"}
    assert by_kind[ScheduleKind.HEARTBEAT].status is TriggerStatus.PENDING
    assert engine.get_schedule(reminder.id).status is ScheduleStatus.COMPLETED  # type: ignore[union-attr]
    assert engine.get_schedule(task.id).status is ScheduleStatus.COMPLETED  # type: ignore[union-attr]
    assert engine.get_schedule(heartbeat.id).next_fire_at == due + timedelta(hours=1)  # type: ignore[union-attr]

    # 重启后三条触发记录都还在（同一持久化存储）
    reopened_schedules, reopened_triggers = _paths(tmp_path)
    reopened = SchedulerStore(reopened_schedules, reopened_triggers, clock=clock)
    assert len(reopened.list_triggers()) == 3

    # 受控消费者只消费 TASK/HEARTBEAT，不会额外发通知或触发模型/Goal
    async def task_consumer(_trigger: TriggerRecord) -> tuple[TriggerStatus, str]:
        return TriggerStatus.PROCESSED, "task_consumer_accepted"

    async def heartbeat_consumer(_trigger: TriggerRecord) -> TriggerStatus:
        return TriggerStatus.SKIPPED

    engine2 = UnifiedScheduler(
        reopened,
        TypedEventBus(),
        clock=clock,
        interval_s=9999,
        consumers={
            ScheduleKind.TASK: task_consumer,
            ScheduleKind.HEARTBEAT: heartbeat_consumer,
        },
    )
    assert await engine2.tick() == 0
    triggers = {t.schedule_kind: t for t in reopened.list_triggers()}
    assert triggers[ScheduleKind.TASK].status is TriggerStatus.PROCESSED
    assert triggers[ScheduleKind.TASK].detail == "task_consumer_accepted"
    assert triggers[ScheduleKind.HEARTBEAT].status is TriggerStatus.SKIPPED
    assert len(notices) == 1, "TASK/HEARTBEAT 默认不产生提醒通知"
    jsonl = await asyncio.to_thread(lambda: list(tmp_path.rglob("*.jsonl")))
    assert jsonl == [], "调度不创建 Goal/会话事实"


# ---------------------------------------------------------------- T03-05 / T03-09


async def test_t03_05_duplicate_scan_does_not_duplicate_trigger_record(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    engine, store, _bus, _notices = _build(tmp_path, clock)
    first = START + timedelta(minutes=1)
    sched = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_fixed(first, 600.0),
        payload={"k": "v"},
    )
    clock.advance(60)
    assert await engine.tick() == 1
    assert await engine.tick() == 0
    triggers = store.list_triggers(schedule_id=sched.id)
    assert len(triggers) == 1
    original = triggers[0]

    # 同一 (schedule_id, version, scheduled_for) 的重复落盘请求幂等
    duplicate = build_trigger_record(
        sched,
        scheduled_for=first,
        fired_at=first,
        reason=TriggerReason.SCHEDULED,
        fire_count=1,
    )
    assert duplicate.id == original.id == trigger_id_for(sched.id, 1, first)
    assert duplicate.dedupe_key == original.dedupe_key == dedupe_key_for(sched.id, 1, first)
    stored, created = store.record_trigger(duplicate)
    assert created is False
    assert stored.id == original.id
    assert len(store.list_triggers(schedule_id=sched.id)) == 1


async def test_t03_09_crash_boundary_reminder_recovers_without_duplicate(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    clock_first = clock

    def crash(trigger: TriggerRecord) -> None:
        raise RuntimeError("simulated crash after trigger persisted")

    engine, _store, _bus, notices = _build(tmp_path, clock_first, fault_hook=crash)
    due = START + timedelta(minutes=1)
    sched = engine.create_schedule(
        kind=ScheduleKind.REMINDER,
        timing=_one_shot(due),
        payload={"text": "崩溃边界"},
    )
    clock.advance(60)
    with pytest.raises(RuntimeError, match="simulated crash"):
        await engine.tick()

    # 故障注入点：触发记录已落盘、调度状态尚未推进
    assert notices == []
    raw_schedules = _read_json(tmp_path / "scheduler" / "schedules.json")
    assert raw_schedules[0]["status"] == "active"
    assert raw_schedules[0]["fire_count"] == 0
    assert _ts(raw_schedules[0]["next_fire_at"]) == due
    raw_triggers = _read_json(tmp_path / "scheduler" / "triggers.json")
    assert len(raw_triggers) == 1
    assert raw_triggers[0]["id"] == trigger_id_for(sched.id, 1, due)
    assert raw_triggers[0]["status"] == "pending"
    assert _ts(raw_triggers[0]["scheduled_for"]) == due

    # 重启：恢复既有触发记录并补完调度推进，不重复生成触发
    engine2, store2, _bus2, notices2 = _build(tmp_path, clock)
    assert await engine2.tick() == 0
    assert [n.text for n in notices2] == ["崩溃边界"]
    triggers = store2.list_triggers(schedule_id=sched.id)
    assert len(triggers) == 1
    assert triggers[0].id == trigger_id_for(sched.id, 1, due)
    assert triggers[0].status is TriggerStatus.PROCESSED
    recovered = engine2.get_schedule(sched.id)
    assert recovered is not None
    assert recovered.status is ScheduleStatus.COMPLETED
    assert recovered.fire_count == 1
    assert recovered.last_fired_at == due

    assert await engine2.tick() == 0
    assert len(notices2) == 1


async def test_t03_09_crash_boundary_task_recovers_and_stays_pending(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)

    def crash(_trigger: TriggerRecord) -> None:
        raise RuntimeError("boom")

    engine, _store, _bus, _notices = _build(tmp_path, clock, fault_hook=crash)
    due = START + timedelta(minutes=1)
    sched = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_one_shot(due),
        payload={"objective": "crash-task"},
    )
    clock.advance(60)
    with pytest.raises(RuntimeError, match="boom"):
        await engine.tick()

    engine2, store2, _bus2, notices2 = _build(tmp_path, clock)
    assert await engine2.tick() == 0
    assert notices2 == []
    triggers = store2.list_triggers(schedule_id=sched.id)
    assert len(triggers) == 1
    assert triggers[0].status is TriggerStatus.PENDING
    recovered = engine2.get_schedule(sched.id)
    assert recovered is not None
    assert recovered.status is ScheduleStatus.COMPLETED
    assert recovered.fire_count == 1
    confirmed = store2.confirm_trigger(triggers[0].id, now=clock.now(), detail="seen")
    assert confirmed.status is TriggerStatus.PROCESSED
    assert confirmed.detail == "seen"


# ---------------------------------------------------------------- T03-06


async def test_t03_06_schedule_state_and_trigger_records_persist_consistently(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(start=START)
    engine, store, _bus, _notices = _build(tmp_path, clock)
    due = START + timedelta(minutes=1)
    sched = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_one_shot(due),
        payload={"x": 1},
    )
    clock.advance(60)
    assert await engine.tick() == 1

    raw_schedules = _read_json(tmp_path / "scheduler" / "schedules.json")
    raw_triggers = _read_json(tmp_path / "scheduler" / "triggers.json")
    assert len(raw_schedules) == 1 and len(raw_triggers) == 1
    sraw, traw = raw_schedules[0], raw_triggers[0]
    assert sraw["id"] == sched.id
    assert sraw["status"] == "completed"
    assert sraw["next_fire_at"] is None
    assert sraw["fire_count"] == 1
    assert _ts(sraw["last_fired_at"]) == due
    assert sraw["version"] == 1
    assert _ts(sraw["updated_at"]) == due

    assert traw["id"] == trigger_id_for(sched.id, 1, due)
    assert traw["dedupe_key"] == dedupe_key_for(sched.id, 1, due)
    assert traw["schedule_id"] == sched.id
    assert traw["schedule_version"] == sraw["version"]
    assert _ts(traw["scheduled_for"]) == due
    assert _ts(traw["fired_at"]) == due
    assert traw["status"] == "pending"
    assert traw["payload"] == {"x": 1}

    reloaded = SchedulerStore(*_paths(tmp_path), clock=clock)
    assert reloaded.get_schedule(sched.id) == engine.get_schedule(sched.id)
    assert reloaded.list_triggers() == store.list_triggers()

    later = due + timedelta(seconds=5)
    confirmed = reloaded.confirm_trigger(traw["id"], now=later, detail="ok")
    assert confirmed.status is TriggerStatus.PROCESSED
    assert confirmed.processed_at == later
    assert confirmed.updated_at == later
    assert confirmed.detail == "ok"
    assert _read_json(tmp_path / "scheduler" / "triggers.json")[0]["status"] == "processed"


# ---------------------------------------------------------------- T03-07 / T03-08


async def test_t03_07_restart_recovers_future_schedules_and_pending_triggers(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(start=START)
    engine1, _store1, _bus1, notices1 = _build(tmp_path, clock)
    future_due = START + timedelta(minutes=5)
    reminder = engine1.create_schedule(
        kind=ScheduleKind.REMINDER,
        timing=_one_shot(future_due),
        payload={"text": "重启后提醒"},
    )
    task = engine1.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_one_shot(START + timedelta(minutes=1)),
        payload={"task": "pending"},
    )
    clock.advance(60)
    assert await engine1.tick() == 1
    assert notices1 == []
    pending = _build_triggers(engine1, task.id)
    assert len(pending) == 1
    pending_id = pending[0].id
    assert pending[0].status is TriggerStatus.PENDING
    # 未来调度在重启前未被改动
    assert engine1.get_schedule(reminder.id).next_fire_at == future_due  # type: ignore[union-attr]

    # 重启 1：未来调度到点触发；未处理触发保持 PENDING
    engine2, store2, _bus2, notices2 = _build(tmp_path, clock)
    assert engine2.get_schedule(reminder.id) is not None
    assert engine2.get_schedule(reminder.id).next_fire_at == future_due  # type: ignore[union-attr]
    clock.advance(240)
    assert await engine2.tick() == 1
    assert [n.text for n in notices2] == ["重启后提醒"]
    triggers = {t.id: t for t in store2.list_triggers()}
    assert len(triggers) == 2
    assert triggers[pending_id].status is TriggerStatus.PENDING
    assert store2.confirm_trigger(pending_id, now=clock.now(), detail="picked").status is (
        TriggerStatus.PROCESSED
    )

    # 重启 2：已处理触发不再生成/重放
    engine3, store3, _bus3, notices3 = _build(tmp_path, clock)
    assert await engine3.tick() == 0
    assert notices3 == []
    assert len(store3.list_triggers()) == 2
    assert store3.get_trigger(pending_id).status is TriggerStatus.PROCESSED  # type: ignore[union-attr]
    assert store3.stale_triggers() == []


def _build_triggers(engine: UnifiedScheduler, schedule_id: str) -> list[TriggerRecord]:
    return engine.list_triggers(schedule_id=schedule_id)


async def test_t03_08_processed_trigger_not_regenerated_after_restart(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    engine1, _store1, _bus1, notices1 = _build(tmp_path, clock)
    once_due = START + timedelta(minutes=1)
    once = engine1.create_schedule(
        kind=ScheduleKind.REMINDER,
        timing=_one_shot(once_due),
        payload={"text": "一次性"},
    )
    rec_first = START + timedelta(minutes=2)
    rec = engine1.create_schedule(
        kind=ScheduleKind.REMINDER,
        timing=_fixed(rec_first, 600.0),
        payload={"text": "周期"},
    )
    clock.advance(60)
    assert await engine1.tick() == 1
    clock.advance(60)
    assert await engine1.tick() == 1
    assert [n.text for n in notices1] == ["一次性", "周期"]
    once_trigger = engine1.list_triggers(schedule_id=once.id)[0]
    rec_trigger = engine1.list_triggers(schedule_id=rec.id)[0]

    clock.advance(600)  # 时间已远超拜一次性的 due；周期到下一周期
    engine2, store2, _bus2, notices2 = _build(tmp_path, clock)
    assert await engine2.tick() == 1
    assert [n.text for n in notices2] == ["周期"], "已处理的一次性提醒不得重发"
    once_triggers = store2.list_triggers(schedule_id=once.id)
    assert len(once_triggers) == 1
    assert once_triggers[0].id == once_trigger.id
    assert once_triggers[0].status is TriggerStatus.PROCESSED
    assert store2.get_schedule(once.id).fire_count == 1  # type: ignore[union-attr]
    rec_triggers = store2.list_triggers(schedule_id=rec.id)
    assert len(rec_triggers) == 2
    assert rec_triggers[0].id == rec_trigger.id
    assert rec_triggers[1].scheduled_for == rec_first + timedelta(minutes=10)
    assert store2.get_schedule(rec.id).fire_count == 2  # type: ignore[union-attr]


# ---------------------------------------------------------------- T03-10


@pytest.mark.parametrize(
    ("policy", "expected_times", "expected_created", "expected_reason"),
    [
        (MissedPolicy.SKIP, [], 0, None),
        (
            MissedPolicy.COALESCE,
            [START + timedelta(minutes=31)],
            1,
            TriggerReason.MISSED_COALESCE,
        ),
        (
            MissedPolicy.CATCH_UP,
            [START + timedelta(minutes=21), START + timedelta(minutes=31)],
            2,
            TriggerReason.MISSED_CATCH_UP,
        ),
    ],
)
async def test_t03_10_missed_policies_end_to_end(
    tmp_path: Path,
    policy: MissedPolicy,
    expected_times: list[datetime],
    expected_created: int,
    expected_reason: TriggerReason | None,
) -> None:
    clock = FrozenClock(start=START)
    engine, store, _bus, _notices = _build(tmp_path / policy.value, clock)
    first = START + timedelta(minutes=1)
    sched = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_fixed(first, 600.0),
        missed_policy=policy,
        catch_up_limit=2,
        missed_grace_seconds=60.0,
        payload={"policy": policy.value},
    )
    clock.advance(36 * 60)
    created = await engine.tick()
    assert created == expected_created
    triggers = store.list_triggers(schedule_id=sched.id)
    assert [t.scheduled_for for t in triggers] == expected_times
    if expected_reason is not None:
        assert all(t.trigger_reason is expected_reason for t in triggers)
    if policy is MissedPolicy.CATCH_UP:
        assert all(t.missed_count == 1 for t in triggers)
    if policy is MissedPolicy.COALESCE:
        assert triggers[0].missed_count == 4
    updated = engine.get_schedule(sched.id)
    assert updated is not None
    assert updated.next_fire_at == START + timedelta(minutes=41)
    assert updated.fire_count == expected_created
    assert updated.status is ScheduleStatus.ACTIVE


async def test_t03_10_default_policy_is_bounded_coalesce_and_one_shot_skip(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(start=START)
    engine, store, _bus, _notices = _build(tmp_path, clock)
    sched = engine.create_schedule(
        kind=ScheduleKind.HEARTBEAT,
        timing=_fixed(START + timedelta(minutes=1), 600.0),
    )
    assert sched.missed_policy is MissedPolicy.COALESCE
    assert sched.catch_up_limit == 3

    skipped_once = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_one_shot(START + timedelta(minutes=1)),
        missed_policy=MissedPolicy.SKIP,
        payload={"task": "skip-me"},
    )
    clock.advance(36 * 60)
    await engine.tick()
    # 默认 COALESCE：多次错过只产生一条补偿触发，不会突发多条
    assert len(store.list_triggers(schedule_id=sched.id)) == 1
    # 一次性 SKIP 过期：直接完成，不产生触发
    assert store.list_triggers(schedule_id=skipped_once.id) == []
    completed = engine.get_schedule(skipped_once.id)
    assert completed is not None
    assert completed.status is ScheduleStatus.COMPLETED
    assert completed.next_fire_at is None


# ---------------------------------------------------------------- T03-11


async def test_t03_11_pause_resume_modify_cancel_handle_pending_triggers(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(start=START)
    engine, store, _bus, _notices = _build(tmp_path, clock)
    first = START + timedelta(minutes=1)
    sched = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_fixed(first, 600.0),
        payload={"v": 1},
    )
    clock.advance(60)
    assert await engine.tick() == 1
    p1 = store.list_triggers(schedule_id=sched.id)[0]
    assert p1.status is TriggerStatus.PENDING

    paused = engine.pause_schedule(sched.id)
    assert paused.status is ScheduleStatus.PAUSED
    assert paused.version == 2
    assert paused.next_fire_at == first + timedelta(minutes=10)
    stored_p1 = store.get_trigger(p1.id)
    assert stored_p1 is not None
    assert stored_p1.status is TriggerStatus.CANCELLED
    assert stored_p1.detail == "schedule_paused"

    clock.advance(600)
    assert await engine.tick() == 0
    assert len(store.list_triggers(schedule_id=sched.id)) == 1

    resumed = engine.resume_schedule(sched.id)
    assert resumed.status is ScheduleStatus.ACTIVE
    assert resumed.version == 3
    assert resumed.next_fire_at == first + timedelta(minutes=10)
    assert await engine.tick() == 1
    p2 = [t for t in store.list_triggers(schedule_id=sched.id) if t.status is TriggerStatus.PENDING]
    assert len(p2) == 1
    assert p2[0].schedule_version == 3
    assert p2[0].scheduled_for == first + timedelta(minutes=10)

    modified = engine.modify_schedule(
        sched.id,
        timing=_fixed(first + timedelta(minutes=11), 300.0),
    )
    assert modified.version == 4
    assert modified.next_fire_at == first + timedelta(minutes=11)
    p2_after = store.get_trigger(p2[0].id)
    assert p2_after is not None
    assert p2_after.status is TriggerStatus.CANCELLED
    assert p2_after.detail == "schedule_modified"

    clock.advance(60)
    assert await engine.tick() == 1
    p3 = [t for t in store.list_triggers(schedule_id=sched.id) if t.status is TriggerStatus.PENDING]
    assert len(p3) == 1
    assert p3[0].schedule_version == 4
    assert p3[0].scheduled_for == first + timedelta(minutes=11)
    assert engine.get_schedule(sched.id).next_fire_at == first + timedelta(minutes=16)  # type: ignore[union-attr]

    assert engine.cancel_schedule(sched.id) is True
    assert engine.cancel_schedule(sched.id) is False
    cancelled = engine.get_schedule(sched.id)
    assert cancelled is not None
    assert cancelled.status is ScheduleStatus.CANCELLED
    assert cancelled.next_fire_at is None
    assert cancelled.version == 5
    p3_after = store.get_trigger(p3[0].id)
    assert p3_after is not None
    assert p3_after.status is TriggerStatus.CANCELLED
    assert p3_after.detail == "schedule_cancelled"

    clock.advance(3600)
    assert await engine.tick() == 0
    assert all(
        t.status is TriggerStatus.CANCELLED for t in store.list_triggers(schedule_id=sched.id)
    )


async def test_t03_11_modify_payload_keeps_next_and_completed_cannot_modify(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(start=START)
    engine, _store, _bus, _notices = _build(tmp_path, clock)
    due = START + timedelta(hours=1)
    sched = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_one_shot(due),
        payload={"text": "旧"},
    )
    clock.advance(30)
    updated = engine.modify_schedule(sched.id, payload={"text": "新"})
    assert updated.version == 2
    assert updated.payload == {"text": "新"}
    assert updated.next_fire_at == due
    assert engine.modify_schedule(sched.id, payload={"text": "新"}) == updated

    completed = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_one_shot(START + timedelta(minutes=2)),
        payload={"text": "完成"},
    )
    clock.advance(120)
    await engine.tick()
    assert engine.get_schedule(completed.id).status is ScheduleStatus.COMPLETED  # type: ignore[union-attr]
    with pytest.raises(ValueError):
        engine.modify_schedule(completed.id, payload={"text": "改"})
    with pytest.raises(ValueError):
        engine.pause_schedule(completed.id)


async def test_t03_11_stale_triggers_and_terminal_transitions(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    engine, store, _bus, _notices = _build(tmp_path, clock)
    first = START + timedelta(minutes=1)
    sched = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_fixed(first, 60.0),
        missed_policy=MissedPolicy.CATCH_UP,
        catch_up_limit=4,
    )
    clock.advance(240)
    assert await engine.tick() == 4
    triggers = store.list_triggers(schedule_id=sched.id)
    assert len(triggers) == 4

    now = clock.now()
    t1, t2, t3, t4 = triggers
    assert store.confirm_trigger(t1.id, now=now, detail="confirmed").status is (
        TriggerStatus.PROCESSED
    )
    assert store.skip_trigger(t2.id, now=now, detail="skipped").status is TriggerStatus.SKIPPED
    assert store.cancel_trigger(t3.id, now=now, detail="cancelled").status is (
        TriggerStatus.CANCELLED
    )
    failed = store.fail_trigger(t4.id, now=now, detail="boom")
    assert failed.status is TriggerStatus.FAILED
    assert failed.detail == "boom"
    assert failed.processed_at == now and failed.updated_at == now
    with pytest.raises(ValueError):
        store.confirm_trigger(t1.id, now=now)
    with pytest.raises(KeyError):
        store.confirm_trigger("trg_missing", now=now)
    with pytest.raises(ValueError):
        store.transition_trigger(t1.id, TriggerStatus.PENDING, now=now)

    engine.cancel_schedule(sched.id)
    # 版本变化导致 PENDING 触发过期：恢复阶段取消但不执行
    sched2 = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_fixed(START + timedelta(minutes=10), 3600.0),
    )
    clock.advance(6 * 60)  # now = START+10min
    assert await engine.tick() == 1
    pending = store.list_triggers(schedule_id=sched2.id)[0]
    current = engine.get_schedule(sched2.id)
    assert current is not None
    store.put_schedule(
        current.model_copy(update={"version": current.version + 1, "updated_at": clock.now()})
    )
    assert [t.id for t in store.stale_triggers()] == [pending.id]
    assert await engine.tick() == 0
    stale = store.get_trigger(pending.id)
    assert stale is not None
    assert stale.status is TriggerStatus.CANCELLED
    assert stale.detail == "stale_trigger"


# ---------------------------------------------------------------- T03-13


async def test_t03_13_clock_rollback_does_not_duplicate_or_lose_schedule(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    engine, store, _bus, notices = _build(tmp_path, clock)
    first = START + timedelta(minutes=1)
    sched = engine.create_schedule(
        kind=ScheduleKind.REMINDER,
        timing=_fixed(first, 600.0),
        payload={"text": "时钟回拨"},
    )
    clock.advance(60)
    assert await engine.tick() == 1
    assert len(notices) == 1
    assert engine.get_schedule(sched.id).next_fire_at == first + timedelta(minutes=10)  # type: ignore[union-attr]

    # 系统时间回拨 5 分钟：pc 时刻倒回，持久化调度不应被触发或重置
    clock.advance(-300)
    assert await engine.tick() == 0
    assert len(notices) == 1
    assert len(store.list_triggers(schedule_id=sched.id)) == 1
    assert engine.get_schedule(sched.id).next_fire_at == first + timedelta(minutes=10)  # type: ignore[union-attr]

    clock.advance(900)
    assert await engine.tick() == 1
    assert len(notices) == 2
    assert notices[1].scheduled_for == first + timedelta(minutes=10)
    assert notices[1].fired_at == first + timedelta(minutes=10)
    assert engine.get_schedule(sched.id).fire_count == 2  # type: ignore[union-attr]


# ---------------------------------------------------------------- T03-15


async def test_t03_15_lifecycle_start_is_idempotent_and_stop_cleans_resources(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(start=START)
    engine, store, _bus, _notices = _build(tmp_path, clock)
    first = START + timedelta(minutes=1)
    sched = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_fixed(first, 3600.0),
    )
    engine.start()
    task1 = engine._task
    assert task1 is not None and not task1.done() and engine._running is True
    engine.start()
    assert engine._task is task1, "重复 start 不得创建第二个循环"

    await engine.stop()
    assert engine._task is None
    assert engine._running is False
    await engine.stop()  # 可重复调用

    # 停止期间不产生新调度
    clock.advance(60)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert store.list_triggers(schedule_id=sched.id) == []

    # 重新启动后再停止仍干净
    engine.start()
    task2 = engine._task
    assert task2 is not None and task2 is not task1
    await engine.stop()
    assert engine._task is None and engine._running is False
    # 显式 tick 仍可确定性工作
    assert await engine.tick() == 1
    assert len(store.list_triggers(schedule_id=sched.id)) == 1


async def test_t03_15_corrupt_state_fails_lifecycle_start(tmp_path: Path) -> None:
    root = tmp_path / "corrupt"
    schedules, triggers = _paths(root)
    schedules.parent.mkdir(parents=True, exist_ok=True)
    schedules.write_text("{ not valid json", encoding="utf-8")
    clock = FrozenClock(start=START)
    store = SchedulerStore(schedules, triggers, clock=clock)
    bus = TypedEventBus()
    engine = UnifiedScheduler(store, bus, clock=clock, interval_s=9999)

    with pytest.raises(SchedulerStateError):
        engine.start()
    assert engine._task is None
    assert engine._running is False

    lifecycle = RuntimeLifecycle()
    lifecycle.register(
        "reminders",
        phase=ServicePhase.EVENT_PRODUCER,
        start=engine.start,
        stop=engine.stop,
    )
    with pytest.raises(SchedulerStateError):
        await lifecycle.start()
    assert lifecycle.state is LifecycleState.FAILED
    await lifecycle.stop()
    assert lifecycle.state is LifecycleState.STOPPED
    assert engine._task is None and engine._running is False


async def test_t03_15_reminder_shell_start_stop_task_name_compat(tmp_path: Path) -> None:
    """旧 ReminderScheduler 外壳的 start/stop/_task/_running 行为保持兼容。"""
    clock = FrozenClock(start=START)
    store = ReminderStore(tmp_path / "reminders.json", clock=clock)
    bus = TypedEventBus()
    scheduler = ReminderScheduler(store, bus, clock=clock, interval_s=9999)
    scheduler.start()
    assert scheduler._task is not None
    assert scheduler._task.get_name() == "reminder-scheduler"
    assert scheduler._running is True
    scheduler.start()
    assert scheduler._task is not None
    await scheduler.stop()
    assert scheduler._task is None
    assert scheduler._running is False


def test_schedule_definition_requires_positive_version() -> None:
    with pytest.raises(ValidationError):
        ScheduleDefinition(
            id="x",
            kind=ScheduleKind.TASK,
            timing=_one_shot(START),
            version=0,
            created_at=START,
            updated_at=START,
        )
