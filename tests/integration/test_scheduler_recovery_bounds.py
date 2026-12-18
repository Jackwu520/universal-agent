"""TASK-03 两项补充核查的定向证据（TASK-04 实施前核实）。

1. CATCH_UP 批量产生触发记录时部分写入后崩溃：重启后补齐剩余记录且不重复。
2. 固定间隔调度长期离线后恢复：不逐条遍历错过的周期，有界处理且时刻正确。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.platform.infrastructure.scheduler.contracts import (
    MissedPolicy,
    ScheduleKind,
    ScheduleTiming,
    ScheduleType,
    TriggerStatus,
)
from universal_agent.platform.infrastructure.scheduler.engine import UnifiedScheduler
from universal_agent.platform.infrastructure.scheduler.store import SchedulerStore

START = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)


def _paths(root: Path) -> tuple[Path, Path]:
    base = root / "scheduler"
    return base / "schedules.json", base / "triggers.json"


class _CrashAfterStore(SchedulerStore):
    """在第 N 次 `record_trigger` 调用时抛错，模拟写盘中途进程崩溃。"""

    def __init__(self, *args: Any, fail_on_call: int, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._fail_on_call = fail_on_call
        self.record_calls = 0

    def record_trigger(self, trigger: Any) -> Any:
        self.record_calls += 1
        if self.record_calls == self._fail_on_call:
            raise RuntimeError("simulated crash during record_trigger")
        return super().record_trigger(trigger)


def _fixed(first: datetime, seconds: float) -> ScheduleTiming:
    return ScheduleTiming(
        type=ScheduleType.FIXED_INTERVAL,
        first_fire_at=first,
        interval_seconds=seconds,
    )


async def test_catch_up_partial_write_crash_recovers_remaining_without_duplicates(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(start=START)
    schedules, triggers = _paths(tmp_path)
    store = _CrashAfterStore(schedules, triggers, clock=clock, fail_on_call=4)
    engine = UnifiedScheduler(store, TypedEventBus(), clock=clock, interval_s=9999)

    # 11 个到期实例（0..600s，60s 间隔），CATCH_UP limit=5 → 应记录最后 5 个（360..600）。
    schedule = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_fixed(START, 60.0),
        missed_policy=MissedPolicy.CATCH_UP,
        catch_up_limit=5,
        missed_grace_seconds=10.0,
        schedule_id="sch_catchup_crash",
    )
    assert schedule.id == "sch_catchup_crash"
    clock.advance(600)

    with pytest.raises(RuntimeError, match="simulated crash"):
        await engine.tick()
    assert store.record_calls == 4, "崩溃前应已成功写入 3 条触发记录"

    # 磁盘上：3 条 PENDING 触发记录，但调度状态尚未推进。
    persisted_store = SchedulerStore(schedules, triggers, clock=clock)
    persisted_store.load()
    partial = persisted_store.list_triggers()
    assert len(partial) == 3
    assert all(t.status is TriggerStatus.PENDING for t in partial)
    assert persisted_store.get_schedule("sch_catchup_crash").next_fire_at == START  # type: ignore[union-attr]

    # 重启：新 store/engine（同一时刻）→ 补齐剩余 2 条，不重复已写入的 3 条。
    restarted_store = SchedulerStore(schedules, triggers, clock=clock)
    restarted = UnifiedScheduler(restarted_store, TypedEventBus(), clock=clock, interval_s=9999)
    created = await restarted.tick()
    assert created == 2

    recovered = restarted_store.list_triggers()
    assert len(recovered) == 5
    expected = [START + timedelta(seconds=60 * k) for k in range(6, 11)]
    assert [t.scheduled_for for t in recovered] == expected
    assert len({t.id for t in recovered}) == 5
    assert len({t.dedupe_key for t in recovered}) == 5
    assert all(t.status is TriggerStatus.PENDING for t in recovered)

    sched = restarted_store.get_schedule("sch_catchup_crash")
    assert sched is not None
    assert sched.next_fire_at == START + timedelta(seconds=660)
    assert sched.fire_count == 5

    # 再跑一次不产生任何新记录（幂等）。
    assert await restarted.tick() == 0
    assert len(restarted_store.list_triggers()) == 5


async def test_catch_up_crash_after_all_records_before_advance_does_not_duplicate(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(start=START)
    schedules, triggers = _paths(tmp_path)

    def boom(_trigger: object) -> None:
        raise RuntimeError("crash before advance_schedule")

    store = SchedulerStore(schedules, triggers, clock=clock)
    engine = UnifiedScheduler(store, TypedEventBus(), clock=clock, interval_s=9999, fault_hook=boom)
    engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=_fixed(START, 60.0),
        missed_policy=MissedPolicy.CATCH_UP,
        catch_up_limit=5,
        missed_grace_seconds=10.0,
        schedule_id="sch_catchup_advance",
    )
    clock.advance(600)
    with pytest.raises(RuntimeError, match="crash before advance"):
        await engine.tick()

    persisted = SchedulerStore(schedules, triggers, clock=clock)
    persisted.load()
    assert len(persisted.list_triggers()) == 5, "5 条触发记录已落盘"
    assert persisted.get_schedule("sch_catchup_advance").next_fire_at == START  # type: ignore[union-attr]

    restarted_store = SchedulerStore(schedules, triggers, clock=clock)
    restarted = UnifiedScheduler(restarted_store, TypedEventBus(), clock=clock, interval_s=9999)
    assert await restarted.tick() == 0
    recovered = restarted_store.list_triggers()
    assert len(recovered) == 5
    assert [t.scheduled_for for t in recovered] == [
        START + timedelta(seconds=60 * k) for k in range(6, 11)
    ]
    sched = restarted_store.get_schedule("sch_catchup_advance")
    assert sched is not None
    assert sched.next_fire_at == START + timedelta(seconds=660)
    assert sched.fire_count == 5


async def test_long_offline_fixed_interval_recovers_in_constant_time(tmp_path: Path) -> None:
    """1 秒间隔、离线 10 年（3.15 亿个错过周期）：O(1) 窗口计算，不逐条遍历。"""
    clock = FrozenClock(start=START)
    schedules, triggers = _paths(tmp_path)
    store = SchedulerStore(schedules, triggers, clock=clock, max_history=100)
    engine = UnifiedScheduler(store, TypedEventBus(), clock=clock, interval_s=9999)

    for sid, policy, limit in (
        ("sch_long_coalesce", MissedPolicy.COALESCE, 3),
        ("sch_long_skip", MissedPolicy.SKIP, 3),
        ("sch_long_catchup", MissedPolicy.CATCH_UP, 3),
    ):
        engine.create_schedule(
            kind=ScheduleKind.TASK,
            timing=_fixed(START, 1.0),
            missed_policy=policy,
            catch_up_limit=limit,
            missed_grace_seconds=5.0,
            schedule_id=sid,
        )

    offline_seconds = 3650 * 86400  # 10 年
    clock.advance(offline_seconds)
    last_due = START + timedelta(seconds=offline_seconds)

    t0 = time.perf_counter()
    created = await engine.tick()
    elapsed = time.perf_counter() - t0

    assert elapsed < 2.0, f"长期离线恢复耗时 {elapsed:.3f}s，疑似逐条遍历错过周期"
    # 重启时刻正好等于最新一次计划时刻（未超出 grace）：
    # COALESCE 1 条 + SKIP 1 条（只触发最近一次）+ CATCH_UP 3 条（上限），共 5 条有界记录。
    assert created == 5

    coalesce = store.list_triggers(schedule_id="sch_long_coalesce")
    assert len(coalesce) == 1
    assert coalesce[0].scheduled_for == last_due
    assert coalesce[0].missed_count == offline_seconds + 1
    coalesce_sched = store.get_schedule("sch_long_coalesce")
    assert coalesce_sched is not None
    assert coalesce_sched.next_fire_at == last_due + timedelta(seconds=1)

    skip = store.list_triggers(schedule_id="sch_long_skip")
    assert len(skip) == 1
    assert skip[0].scheduled_for == last_due
    assert skip[0].trigger_reason.value == "scheduled"
    skip_sched = store.get_schedule("sch_long_skip")
    assert skip_sched is not None
    assert skip_sched.next_fire_at == last_due + timedelta(seconds=1)
    assert skip_sched.fire_count == 1

    catchup = store.list_triggers(schedule_id="sch_long_catchup")
    assert len(catchup) == 3
    assert [t.scheduled_for for t in catchup] == [
        last_due - timedelta(seconds=2),
        last_due - timedelta(seconds=1),
        last_due,
    ]
    assert all(t.status is TriggerStatus.PENDING for t in catchup)
    catchup_sched = store.get_schedule("sch_long_catchup")
    assert catchup_sched is not None
    assert catchup_sched.next_fire_at == last_due + timedelta(seconds=1)
    assert catchup_sched.fire_count == 3
