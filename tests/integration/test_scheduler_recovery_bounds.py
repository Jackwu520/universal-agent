"""TASK-03 两项补充核查的定向证据（TASK-04 实施前核实）。

1. CATCH_UP 批量产生触发记录时部分写入后崩溃：重启后补齐剩余记录且不重复。
2. 固定间隔调度长期离线后恢复：不逐条遍历错过的周期，有界处理且时刻正确。
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.clock import FrozenClock
from universal_agent.scheduler import store as store_module
from universal_agent.scheduler.contracts import (
    MissedPolicy,
    ScheduleKind,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleType,
    TriggerRecord,
    TriggerStatus,
)
from universal_agent.scheduler.engine import UnifiedScheduler
from universal_agent.scheduler.store import SchedulerStore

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


async def test_prompt_claim_survives_cancel_restart_and_retention(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    paths = _paths(tmp_path)
    deliveries: list[str] = []

    async def consumer(item: TriggerRecord) -> TriggerStatus:
        disk = SchedulerStore(*paths, clock=clock).get_trigger(item.id)
        assert disk == item and item.claimed_at is not None
        deliveries.append(item.id)
        if len(deliveries) == 1:
            raise asyncio.CancelledError
        return TriggerStatus.PROCESSED

    def rebuild() -> UnifiedScheduler:
        return UnifiedScheduler(
            SchedulerStore(*paths, clock=clock, max_history=1, max_pending_per_schedule=1),
            TypedEventBus(),
            clock=clock,
            consumers={ScheduleKind.SCHEDULE: consumer},
        )

    first = rebuild()
    plan = first.create_schedule(kind=ScheduleKind.SCHEDULE, timing=_fixed(START, 60))
    with pytest.raises(asyncio.CancelledError):
        await first.tick()
    second = rebuild()
    assert await second.tick() == 0
    assert len(deliveries) == 1
    for _ in range(3):
        clock.advance(60)
        assert await second.tick() == 1
    assert len(deliveries) == len(set(deliveries)) == 4
    second.pause_schedule(plan.id)
    third = rebuild()
    assert await third.tick() == 0
    unknown = third.get_trigger(deliveries[0])
    assert unknown and unknown.delivery_uncertain and not third.prompt_running(unknown)
    with pytest.raises(ValueError, match="claim"):
        third.confirm_trigger(unknown.id)
    assert len(third.list_triggers()) == 2


@pytest.mark.parametrize("phase", ["claim", "after_replace", "receipt"])
async def test_prompt_write_failure_reloads_durable_truth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    clock = FrozenClock(start=START)
    paths = _paths(tmp_path)
    seen: list[str] = []

    async def consume(item: TriggerRecord) -> TriggerStatus:
        seen.append(item.id)
        return TriggerStatus.PROCESSED

    store = SchedulerStore(*paths, clock=clock)
    engine = UnifiedScheduler(store, TypedEventBus(), clock=clock)
    engine.create_schedule(
        kind=ScheduleKind.SCHEDULE, timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START)
    )
    assert await engine.tick() == 1  # no consumer: known unclaimed
    with pytest.raises(ValueError, match="claim"):
        engine.confirm_trigger(store.list_triggers()[0].id)
    engine.register_consumer(ScheduleKind.SCHEDULE, consume)
    write = store_module._write_json

    def interrupted(path: Path, data: Any) -> None:
        if path == paths[1] and (phase != "receipt" or data[0]["status"] == "processed"):
            if phase == "after_replace":
                write(path, data)
            raise OSError("io failure")
        write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "_write_json", interrupted)
        if phase == "receipt":
            await engine.tick()
            assert engine.last_error == "prompt receipt: OSError"
        else:
            with pytest.raises(OSError, match="io failure"):
                await engine.tick()
    (item,) = store.list_triggers()
    assert item.status is TriggerStatus.PENDING
    assert item.delivery_uncertain == (phase != "claim")
    assert len(seen) == int(phase == "receipt")
    assert await engine.tick() == 0
    rebuilt = UnifiedScheduler(
        SchedulerStore(*paths, clock=clock),
        TypedEventBus(),
        clock=clock,
        consumers={ScheduleKind.SCHEDULE: consume},
    )
    assert await rebuilt.tick() == 0
    assert seen == ([] if phase == "after_replace" else [item.id])


async def test_legacy_pending_prompt_never_replayed(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    paths = _paths(tmp_path)
    engine = UnifiedScheduler(SchedulerStore(*paths, clock=clock), TypedEventBus(), clock=clock)
    engine.create_schedule(kind=ScheduleKind.SCHEDULE, timing=_fixed(START, 60))
    await engine.tick()
    rows = json.loads(paths[1].read_text(encoding="utf-8"))
    for field in ("claimed_at", "delivery_guarded"):
        rows[0].pop(field)
    paths[1].write_text(json.dumps(rows), encoding="utf-8")
    calls: list[str] = []

    async def consumer(item: TriggerRecord) -> None:
        calls.append(item.id)

    restarted = UnifiedScheduler(
        SchedulerStore(*paths, clock=clock),
        TypedEventBus(),
        clock=clock,
        consumers={ScheduleKind.SCHEDULE: consumer},
    )
    assert await restarted.tick() == 0
    assert not calls and restarted.list_triggers()[0].delivery_uncertain


async def test_partial_prompt_batch_recovers_watermark_and_stale_advance_is_noop(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(start=START)
    paths = _paths(tmp_path)
    store = _CrashAfterStore(
        *paths, clock=clock, max_pending_per_schedule=1, max_history=1, fail_on_call=4
    )
    engine = UnifiedScheduler(store, TypedEventBus(), clock=clock)
    original = engine.create_schedule(
        kind=ScheduleKind.SCHEDULE,
        timing=_fixed(START, 60),
        missed_policy=MissedPolicy.CATCH_UP,
        catch_up_limit=5,
        payload={"max_runs": 4},
    )
    clock.advance(600)
    with pytest.raises(RuntimeError, match="simulated crash"):
        await engine.tick()
    rebuilt = SchedulerStore(*paths, clock=clock, max_pending_per_schedule=1, max_history=1)
    restarted = UnifiedScheduler(rebuilt, TypedEventBus(), clock=clock)
    assert await restarted.tick() == 1
    saved = rebuilt.get_schedule(original.id)
    assert saved and saved.fire_count == 4 and saved.status is ScheduleStatus.COMPLETED
    (last,) = rebuilt.list_triggers(status=TriggerStatus.PENDING)
    assert last.fire_count == 4 and last.id == saved.last_trigger_id
    assert last.scheduled_for == START + timedelta(minutes=9)
    assert (
        rebuilt.advance_schedule(
            original.id,
            expected=original,
            next_fire_at=START,
            complete=False,
            fired_count=8,
            fired_at=START,
            now=clock.now(),
        )
        == saved
    )
    assert rebuilt.get_schedule(original.id) == saved


async def test_pause_between_materialize_and_advance_preserves_new_version(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    store = SchedulerStore(*_paths(tmp_path), clock=clock)
    engine = UnifiedScheduler(
        store,
        TypedEventBus(),
        clock=clock,
        fault_hook=lambda item: store.pause_schedule(item.schedule_id or "", now=START),
    )
    plan = engine.create_schedule(
        kind=ScheduleKind.SCHEDULE, timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START)
    )
    assert await engine.tick() == 1
    paused = store.get_schedule(plan.id)
    assert paused and paused.version == plan.version + 1 and paused.status is ScheduleStatus.PAUSED
    assert paused.next_fire_at == START and paused.fire_count == 0
    assert store.list_triggers()[0].status is TriggerStatus.CANCELLED


async def test_batch_pause_prunes_unclaimed_history_on_disk(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    paths = _paths(tmp_path)
    engine = UnifiedScheduler(
        SchedulerStore(*paths, clock=clock, max_history=1), TypedEventBus(), clock=clock
    )
    schedule = engine.create_schedule(
        kind=ScheduleKind.SCHEDULE, timing=_fixed(START, 60), missed_policy=MissedPolicy.CATCH_UP
    )
    clock.advance(60)
    assert await engine.tick() == 2
    engine.pause_schedule(schedule.id)
    (remaining,) = SchedulerStore(*paths, clock=clock, max_history=1).list_triggers()
    assert remaining.fire_count == 2 and remaining.status is TriggerStatus.CANCELLED


async def test_cancel_before_first_step_releases_slot_not_claim(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    engine = UnifiedScheduler(
        SchedulerStore(*_paths(tmp_path), clock=clock), TypedEventBus(), clock=clock
    )
    engine.create_schedule(kind=ScheduleKind.SCHEDULE, timing=_fixed(START, 60))
    tasks: list[asyncio.Task[None]] = []
    calls: list[str] = []

    def spawn(coro: Any) -> asyncio.Task[None]:
        task: asyncio.Task[None] = asyncio.create_task(coro)
        tasks.append(task)
        if len(tasks) == 1:
            task.cancel()
        return task

    async def consume(item: TriggerRecord) -> None:
        calls.append(item.id)

    engine.register_consumer(ScheduleKind.SCHEDULE, consume, spawn_prompt=spawn)
    await engine.tick()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    await asyncio.sleep(0)
    (old,) = engine.list_triggers()
    assert old.delivery_uncertain and not engine.prompt_running(old) and not calls
    assert await engine.tick() == 0
    clock.advance(60)
    assert await engine.tick() == 1
    await tasks[1]
    assert calls == [engine.list_triggers()[1].id]
    assert engine.get_trigger(old.id) == old


async def test_limit_settlement_retried_without_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FrozenClock(start=START)
    paths = _paths(tmp_path)
    calls: list[str] = []

    async def consume(row: TriggerRecord) -> None:
        calls.append(row.id)

    def rebuild() -> UnifiedScheduler:
        return UnifiedScheduler(
            SchedulerStore(*paths, clock=clock),
            TypedEventBus(),
            clock=clock,
            consumers={ScheduleKind.SCHEDULE: consume},
        )

    engine = rebuild()
    plan = engine.create_schedule(
        kind=ScheduleKind.SCHEDULE, timing=_fixed(START, 60), payload={"max_runs": 1}
    )
    write = store_module._write_json

    def interrupt(path: Path, data: Any) -> None:
        if path == paths[0] and data[0]["status"] == "cancelled":
            raise OSError("settlement write failed")
        write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "_write_json", interrupt)
        assert await engine.tick() == 1
    assert engine.last_error == "prompt receipt: OSError"
    saved = engine.get_schedule(plan.id)
    assert saved and saved.status is ScheduleStatus.COMPLETED and saved.next_fire_at is None
    restarted = rebuild()
    clock.advance(600)
    assert await restarted.tick() == 0
    updated = restarted.get_schedule(plan.id)
    assert updated and updated.status is ScheduleStatus.CANCELLED
    assert calls == [saved.last_trigger_id]
