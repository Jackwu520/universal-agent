"""旧提醒兼容、持久化损坏与有界保留（UA-2 TASK-03：T03-12 / T03-14）。

- T03-12：旧 `reminders.json` 迁移（已完成历史不重发、旧 id 保留、投影写回）、
  旧提醒 API（`ReminderStore` / `ReminderScheduler`）与提醒工具链不降级。
- T03-14：损坏/非法持久化记录 fail-closed，非法记录不会导致未授权调度执行。
- 有界保留：`max_history` / `max_pending_per_schedule` 的淘汰语义。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.extensions.capabilities.contracts.types import ToolContext
from universal_agent.extensions.capabilities.tools.definitions.reminder import build_reminder_tools
from universal_agent.platform.infrastructure.scheduler.contracts import (
    EVENT_NOTICE,
    MissedPolicy,
    ScheduleKind,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleType,
    TriggerReason,
    TriggerRecord,
    TriggerStatus,
    build_trigger_record,
    dedupe_key_for,
)
from universal_agent.platform.infrastructure.scheduler.engine import UnifiedScheduler
from universal_agent.platform.infrastructure.scheduler.reminders import (
    Reminder,
    ReminderKind,
    ReminderScheduler,
    ReminderStore,
)
from universal_agent.platform.infrastructure.scheduler.store import (
    SchedulerStateError,
    SchedulerStore,
)

START = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)


def _paths(root: Path) -> tuple[Path, Path]:
    base = root / "scheduler"
    return base / "schedules.json", base / "triggers.json"


def _legacy_reminder(
    reminder_id: str,
    text: str,
    due_at: datetime,
    *,
    kind: str = "once",
    interval: Any = None,
    done: bool = False,
    fire_count: int = 0,
    last_fired_at: datetime | None = None,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    return {
        "id": reminder_id,
        "text": text,
        "kind": kind,
        "due_at": due_at.isoformat(),
        "created_at": (created_at or START - timedelta(days=1)).isoformat(),
        "interval": interval,
        "done": done,
        "last_fired_at": last_fired_at.isoformat() if last_fired_at is not None else None,
        "fire_count": fire_count,
    }


def _seed_legacy(root: Path, items: list[dict[str, Any]]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    legacy = root / "reminders.json"
    legacy.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    return legacy


def _read_json(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw, list)
    return raw


def _build(
    root: Path,
    clock: FrozenClock,
    *,
    max_history: int = 1000,
    max_pending_per_schedule: int = 200,
) -> tuple[UnifiedScheduler, SchedulerStore, TypedEventBus, list[object]]:
    schedules, triggers = _paths(root)
    store = SchedulerStore(
        schedules,
        triggers,
        legacy_reminders_path=root / "reminders.json",
        clock=clock,
        max_history=max_history,
        max_pending_per_schedule=max_pending_per_schedule,
    )
    bus = TypedEventBus()
    notices: list[object] = []

    async def capture(payload: object) -> None:
        notices.append(payload)

    bus.on(EVENT_NOTICE, capture)
    engine = UnifiedScheduler(store, bus, clock=clock, interval_s=9999)
    return engine, store, bus, notices


# ---------------------------------------------------------------- T03-12


async def test_t03_12_legacy_reminders_migrate_without_replaying_history(tmp_path: Path) -> None:
    legacy = _seed_legacy(
        tmp_path,
        [
            _legacy_reminder(
                "rem_old_due",
                "到期旧提醒",
                START - timedelta(seconds=5),
            ),
            _legacy_reminder(
                "rem_old_future",
                "未来旧提醒",
                START + timedelta(hours=1),
            ),
            _legacy_reminder(
                "rem_old_done",
                "已完成历史",
                START - timedelta(hours=1),
                done=True,
                fire_count=3,
                last_fired_at=START - timedelta(hours=1),
            ),
            _legacy_reminder(
                "rem_old_recurring",
                "周期旧提醒",
                START - timedelta(seconds=10),
                kind="recurring",
                interval=600.0,
                fire_count=2,
                last_fired_at=START - timedelta(seconds=610),
            ),
        ],
    )

    clock = FrozenClock(start=START)
    engine, store, _bus, notices = _build(tmp_path, clock)

    created = await engine.tick()
    assert created == 2, "只应为到期的一次性与周期旧提醒各生成一条触发记录"
    assert {getattr(n, "text", None) for n in notices} == {"到期旧提醒", "周期旧提醒"}

    # 旧 id 原样保留；已完成历史转为 COMPLETED 且不产生触发记录、不重发。
    schedules = {s.id: s for s in store.list_schedules()}
    assert set(schedules) == {
        "rem_old_due",
        "rem_old_future",
        "rem_old_done",
        "rem_old_recurring",
    }
    done = schedules["rem_old_done"]
    assert done.status is ScheduleStatus.COMPLETED
    assert done.fire_count == 3
    assert done.last_fired_at == START - timedelta(hours=1)
    assert store.list_triggers(schedule_id="rem_old_done") == []
    assert not any(getattr(n, "text", None) == "已完成历史" for n in notices)

    # 未来旧提醒保持未触发，next_fire_at 仍是原定时刻。
    future = schedules["rem_old_future"]
    assert future.status is ScheduleStatus.ACTIVE
    assert future.next_fire_at == START + timedelta(hours=1)
    assert store.list_triggers(schedule_id="rem_old_future") == []

    # 到期一次触发后完成；周期推进到下一次且不漂移。
    assert schedules["rem_old_due"].status is ScheduleStatus.COMPLETED
    assert schedules["rem_old_due"].fire_count == 1
    recurring = schedules["rem_old_recurring"]
    assert recurring.status is ScheduleStatus.ACTIVE
    assert recurring.fire_count == 3
    assert recurring.next_fire_at == START + timedelta(seconds=590)

    # 统一库落盘 + 旧投影写回（旧读取方看到的状态一致）。
    assert len(_read_json(_paths(tmp_path)[0])) == 4
    triggers = _read_json(_paths(tmp_path)[1])
    assert len(triggers) == 2
    assert all(t["status"] == "processed" for t in triggers)

    projected = {r["id"]: r for r in _read_json(legacy)}
    assert projected["rem_old_done"]["done"] is True
    assert projected["rem_old_done"]["fire_count"] == 3
    assert projected["rem_old_due"]["done"] is True
    assert projected["rem_old_due"]["fire_count"] == 1
    assert projected["rem_old_future"]["done"] is False
    assert projected["rem_old_future"]["due_at"] == (START + timedelta(hours=1)).isoformat()
    proj_recurring = projected["rem_old_recurring"]
    assert proj_recurring["kind"] == "recurring"
    assert proj_recurring["interval"] == 600.0
    assert proj_recurring["done"] is False
    assert proj_recurring["due_at"] == (START + timedelta(seconds=590)).isoformat()
    # 投影结果可被旧 Reminder 模型读回。
    parsed = Reminder.from_json(proj_recurring)
    assert parsed.id == "rem_old_recurring" and parsed.due_at == recurring.next_fire_at

    # 同一时刻重复扫描不重复；重启后已处理与历史都不重放。
    assert await engine.tick() == 0
    assert len(notices) == 2

    clock2 = FrozenClock(start=START)
    engine2, store2, _bus2, notices2 = _build(tmp_path, clock2)
    assert await engine2.tick() == 0
    assert notices2 == []
    assert len(store2.list_triggers()) == 2
    assert store2.get_schedule("rem_old_done").fire_count == 3  # type: ignore[union-attr]

    # 到周期的下一次：只触发周期旧提醒一次。
    clock2.advance(600)
    assert await engine2.tick() == 1
    assert [getattr(n, "text", None) for n in notices2] == ["周期旧提醒"]
    assert len(store2.list_triggers(schedule_id="rem_old_recurring")) == 2


async def test_t03_12_done_only_legacy_does_not_touch_triggers_or_replay(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(start=START)
    original = [
        _legacy_reminder(
            "rem_hist_1",
            "老历史",
            START - timedelta(days=3),
            done=True,
            fire_count=2,
            last_fired_at=START - timedelta(days=3),
        )
    ]
    legacy = _seed_legacy(tmp_path, original)
    raw_before = legacy.read_text(encoding="utf-8")

    store = SchedulerStore(
        *_paths(tmp_path),
        legacy_reminders_path=legacy,
        clock=clock,
    )
    store.load()
    assert store.load_errors == ()
    schedule = store.get_schedule("rem_hist_1")
    assert schedule is not None
    assert schedule.status is ScheduleStatus.COMPLETED
    assert schedule.next_fire_at is None
    # 迁移只写统一库，不改写旧文件（旧数据原样保留），也不产生触发记录。
    assert legacy.read_text(encoding="utf-8") == raw_before
    assert not _paths(tmp_path)[1].exists()

    engine = UnifiedScheduler(store, TypedEventBus(), clock=clock, interval_s=9999)
    clock.advance(3600)
    assert await engine.tick() == 0
    assert store.list_triggers() == []
    assert store.get_schedule("rem_hist_1").fire_count == 2  # type: ignore[union-attr]


def test_t03_12_legacy_interval_formats_and_invalid_entries_are_reported(tmp_path: Path) -> None:
    legacy = _seed_legacy(
        tmp_path,
        [
            _legacy_reminder(
                "rem_iso",
                "ISO 间隔",
                START + timedelta(minutes=5),
                kind="recurring",
                interval="PT15M",
            ),
            _legacy_reminder(
                "rem_str",
                "数字字符串间隔",
                START + timedelta(minutes=5),
                kind="recurring",
                interval="300",
            ),
            _legacy_reminder(
                "rem_bad_recurring",
                "缺间隔的周期提醒",
                START + timedelta(minutes=5),
                kind="recurring",
                interval=None,
            ),
            {**_legacy_reminder("rem_extra", "多余字段", START), "bogus": 1},
        ],
    )
    store = SchedulerStore(
        *_paths(tmp_path), legacy_reminders_path=legacy, clock=FrozenClock(START)
    )
    store.load()
    schedules = {s.id: s for s in store.list_schedules()}
    assert set(schedules) == {"rem_iso", "rem_str"}
    assert schedules["rem_iso"].timing.interval_seconds == 900.0
    assert schedules["rem_str"].timing.interval_seconds == 300.0
    # 非法旧记录不静默丢弃：记入 load_errors（含文件与索引），原文件保持原样。
    assert len(store.load_errors) == 2
    assert "reminders.json[2]" in store.load_errors[0]
    assert "reminders.json[3]" in store.load_errors[1]
    assert len(_read_json(legacy)) == 4


async def test_t03_12_reminder_tools_work_on_unified_store(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    store = ReminderStore(tmp_path / "reminders.json", clock=clock)
    bus = TypedEventBus()
    scheduler = ReminderScheduler(store, bus, clock=clock, interval_s=9999)
    tools = {tool.name: tool for tool in build_reminder_tools(scheduler)}
    ctx = ToolContext(
        session_id="s1",
        turn=1,
        step=1,
        services={"reminders": scheduler},
    )

    created = await tools["reminder_create"].handler(
        ctx,
        tools["reminder_create"].args_model(
            text="提醒开会",
            due_at="2026-12-12T09:00:00Z",
            kind="once",
        ),
    )
    assert created.is_error is False
    reminder_id = created.value["reminder"]["id"]
    assert reminder_id.startswith("rem_")
    assert created.value["reminder"]["due_at"] == "2026-12-12T09:00:00Z"

    # 统一库里就是一条 REMINDER 调度定义。
    definition = store.scheduler_store.get_schedule(reminder_id)
    assert definition is not None
    assert definition.kind is ScheduleKind.REMINDER
    assert definition.timing.type is ScheduleType.ONE_SHOT

    listed = await tools["reminder_list"].handler(ctx, tools["reminder_list"].args_model())
    assert listed.value["count"] == 1
    assert listed.value["reminders"][0]["id"] == reminder_id

    updated = await tools["reminder_update"].handler(
        ctx,
        tools["reminder_update"].args_model(
            reminder_id=reminder_id,
            text="提醒开会（改）",
            due_at="2026-12-12T10:00:00+08:00",
        ),
    )
    assert updated.is_error is False
    assert updated.value["reminder"]["text"] == "提醒开会（改）"
    assert updated.value["reminder"]["due_at"] == "2026-12-12T02:00:00Z"
    after_update = store.scheduler_store.get_schedule(reminder_id)
    assert after_update is not None and after_update.version == 2  # type: ignore[union-attr]

    bad_kind = await tools["reminder_create"].handler(
        ctx,
        tools["reminder_create"].args_model(text="x", due_at="2026-12-12T09:00:00Z", kind="yearly"),
    )
    assert bad_kind.is_error is True
    bad_recurring = await tools["reminder_create"].handler(
        ctx,
        tools["reminder_create"].args_model(
            text="x", due_at="2026-12-12T09:00:00Z", kind="recurring"
        ),
    )
    assert bad_recurring.is_error is True

    cancelled = await tools["reminder_cancel"].handler(
        ctx, tools["reminder_cancel"].args_model(reminder_id=reminder_id)
    )
    assert cancelled.is_error is False
    assert cancelled.value["cancelled"] is True
    again = await tools["reminder_cancel"].handler(
        ctx, tools["reminder_cancel"].args_model(reminder_id=reminder_id)
    )
    assert again.is_error is True
    assert store.get(reminder_id) is None
    # 取消后兼容投影里也不再出现该提醒。
    assert all(r["id"] != reminder_id for r in _read_json(tmp_path / "reminders.json"))

    missing = await tools["reminder_update"].handler(
        ctx, tools["reminder_update"].args_model(reminder_id=reminder_id, text="x")
    )
    assert missing.is_error is True

    # 到点仍只发通知、不调用任何模型/工具。
    due_created = await tools["reminder_create"].handler(
        ctx, tools["reminder_create"].args_model(text="到点提醒", due_at="2026-12-12T09:00:00Z")
    )
    assert due_created.is_error is False
    clock.advance(3600)
    notices: list[object] = []

    async def capture(payload: object) -> None:
        notices.append(payload)

    bus.on(EVENT_NOTICE, capture)
    assert await scheduler.tick() == 1
    assert [getattr(n, "text", None) for n in notices] == ["到点提醒"]


def test_t03_12_reminder_store_legacy_api_and_projection(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    path = tmp_path / "reminders.json"
    store = ReminderStore(path, clock=clock)

    once = store.create("一次性", due_at=START + timedelta(minutes=5))
    recurring = store.create(
        "周期",
        due_at=START + timedelta(minutes=10),
        kind=ReminderKind.RECURRING,
        interval=timedelta(minutes=10),
    )
    assert {r.id for r in store.all()} == {once.id, recurring.id}
    assert store.due_now(now=START) == []
    due_soon = store.due_now(now=START + timedelta(minutes=6))
    assert [r.id for r in due_soon] == [once.id]

    # 文本更新不改时间；改时间重排并重新激活。
    renamed = store.update(once.id, text="一次性（改）")
    assert renamed.text == "一次性（改）"
    assert renamed.due_at == once.due_at
    rescheduled = store.update(once.id, due_at=START + timedelta(minutes=7))
    assert rescheduled.due_at == START + timedelta(minutes=7)
    assert rescheduled.fire_count == 0 and rescheduled.done is False

    # 存储层直调 mark_fired 语义保持：一次性完成、周期推进不漂移。
    fired = store.mark_fired(once.id, fired_at=START + timedelta(minutes=7))
    assert fired is not None and fired.done is True and fired.fire_count == 1
    assert store.all() == [store.get(recurring.id)]
    assert [r.id for r in store.all(include_done=True)] == [recurring.id, once.id] or {
        r.id for r in store.all(include_done=True)
    } == {once.id, recurring.id}
    assert store.due_now(now=START + timedelta(minutes=7)) == []

    # 投影文件字段兼容旧格式。
    projected = {r["id"]: r for r in _read_json(path)}
    assert projected[once.id]["done"] is True
    assert projected[once.id]["fire_count"] == 1
    assert projected[once.id]["last_fired_at"] == (START + timedelta(minutes=7)).isoformat()
    assert projected[recurring.id]["kind"] == "recurring"
    assert projected[recurring.id]["interval"] == 600.0

    # 重启后旧 API 仍读到同样状态。
    reopened = ReminderStore(path, clock=FrozenClock(start=START))
    assert reopened.get(once.id).done is True  # type: ignore[union-attr]
    assert reopened.get(recurring.id).fire_count == 0  # type: ignore[union-attr]
    assert reopened.load_errors == ()


# ---------------------------------------------------------------- T03-14


@pytest.mark.parametrize(
    ("label", "content"),
    [
        ("invalid_json", "{ not valid json"),
        ("not_array", '{"schedules": []}'),
    ],
)
@pytest.mark.parametrize("target", ["schedules", "triggers"])
def test_t03_14_corrupt_top_level_file_fails_closed(
    tmp_path: Path, target: str, label: str, content: str
) -> None:
    schedules, triggers = _paths(tmp_path)
    path = schedules if target == "schedules" else triggers
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")

    clock = FrozenClock(start=START)
    store = SchedulerStore(
        schedules, triggers, legacy_reminders_path=tmp_path / "reminders.json", clock=clock
    )
    with pytest.raises(SchedulerStateError):
        store.load()

    bus = TypedEventBus()
    notices: list[object] = []

    async def capture(payload: object) -> None:
        notices.append(payload)

    bus.on(EVENT_NOTICE, capture)
    engine = UnifiedScheduler(store, bus, clock=clock, interval_s=9999)
    with pytest.raises(SchedulerStateError):
        engine.start()
    # 启动失败后不留下后台任务/运行标志。
    assert engine._task is None  # type: ignore[attr-defined]
    assert engine._running is False  # type: ignore[attr-defined]
    assert notices == []

    # 旧提醒外壳同样 fail-closed。
    reminder_store = ReminderStore(tmp_path / "other" / "reminders.json", clock=clock)
    (tmp_path / "other" / "scheduler").mkdir(parents=True, exist_ok=True)
    (tmp_path / "other" / "scheduler" / "schedules.json").write_text(content, encoding="utf-8")
    with pytest.raises(SchedulerStateError):
        reminder_store.load()


async def test_t03_14_invalid_records_skipped_and_never_executed(tmp_path: Path) -> None:
    schedules_path, triggers_path = _paths(tmp_path)
    schedules_path.parent.mkdir(parents=True, exist_ok=True)

    clock = FrozenClock(start=START)
    probe_engine = UnifiedScheduler(
        SchedulerStore(_paths(tmp_path / "probe")[0], _paths(tmp_path / "probe")[1], clock=clock),
        TypedEventBus(),
        clock=clock,
        interval_s=9999,
    )
    valid_task = probe_engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(minutes=1)),
        payload={"objective": "合法任务"},
        schedule_id="sch_valid",
    )
    valid_dict = valid_task.model_dump(mode="json")

    valid_reminder = probe_engine.create_schedule(
        kind=ScheduleKind.REMINDER,
        timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(hours=1)),
        payload={"text": "合法提醒"},
        schedule_id="sch_rem_valid",
    )
    valid_reminder_dict = valid_reminder.model_dump(mode="json")

    bad_entries: list[dict[str, Any]] = [
        {**valid_dict, "id": "sch_bad_extra", "bogus": True},
        {
            **valid_dict,
            "id": "sch_bad_naive",
            "next_fire_at": "2026-12-12T08:01:00",
        },
        {**valid_dict, "id": "sch_bad_tz", "timezone": "Mars/Olympus"},
        {
            **valid_dict,
            "id": "sch_bad_daily",
            "timing": {
                "type": "daily",
                "hour": 25,
                "minute": 0,
                "run_at": None,
                "first_fire_at": None,
                "interval_seconds": None,
                "weekdays": [],
            },
        },
        {**valid_dict},  # 重复 id：忽略且记错
    ]
    schedules_path.write_text(
        json.dumps([valid_dict, valid_reminder_dict, *bad_entries], ensure_ascii=False),
        encoding="utf-8",
    )

    # 合法触发记录（REMINDER 已到点但调度 next 还在未来 → 只派发不推进）+ 非法触发记录。
    good_trigger = build_trigger_record(
        valid_reminder,
        scheduled_for=START + timedelta(seconds=5),
        fired_at=START + timedelta(seconds=5),
        reason=TriggerReason.SCHEDULED,
        fire_count=1,
    )
    good_dict = good_trigger.model_dump(mode="json")
    ghost_trigger = build_trigger_record(
        probe_engine.create_schedule(
            kind=ScheduleKind.TASK,
            timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(minutes=1)),
            schedule_id="sch_ghost_probe",
        ),
        scheduled_for=START + timedelta(minutes=1),
        fired_at=START + timedelta(minutes=1),
        reason=TriggerReason.SCHEDULED,
        fire_count=1,
    ).model_copy(update={"id": "trg_ghost", "dedupe_key": "ghost-key", "schedule_id": "sch_gone"})
    bad_triggers: list[dict[str, Any]] = [
        {**good_dict, "id": "trg_bad_status", "dedupe_key": "bad-status", "status": "weird"},
        {
            **good_dict,
            "id": "trg_bad_naive",
            "dedupe_key": "bad-naive",
            "scheduled_for": "2026-12-12T08:00:05",
        },
        {**good_dict},  # 重复 id
    ]
    triggers_path.write_text(
        json.dumps(
            [good_dict, ghost_trigger.model_dump(mode="json"), *bad_triggers],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    bus = TypedEventBus()
    notices: list[object] = []

    async def capture(payload: object) -> None:
        notices.append(payload)

    bus.on(EVENT_NOTICE, capture)
    store = SchedulerStore(
        schedules_path,
        triggers_path,
        legacy_reminders_path=tmp_path / "reminders.json",
        clock=clock,
    )
    engine = UnifiedScheduler(store, bus, clock=clock, interval_s=9999)

    clock.advance(120)
    created = await engine.tick()
    assert created == 1, "只有合法未触发的调度会产生新触发记录"

    # 非法记录被跳过并报告；合法记录照常工作。
    # 5 条非法调度（含重复 id）+ 3 条非法触发记录（含重复 id）都被跳过并报告。
    assert len(store.load_errors) == 8, store.load_errors
    assert sum(1 for e in store.load_errors if e.startswith("schedules.json")) == 5
    assert sum(1 for e in store.load_errors if e.startswith("triggers.json")) == 3
    assert {s.id for s in store.list_schedules()} == {
        "sch_valid",
        "sch_rem_valid",
    }
    assert "sch_bad_extra" not in {s.id for s in store.list_schedules()}

    # 非法调度不会执行：没有它们的触发记录，也没有任何通知/模型调用。
    tasks = store.list_triggers(schedule_id="sch_valid")
    assert len(tasks) == 1 and tasks[0].status is TriggerStatus.PENDING
    assert [getattr(n, "text", None) for n in notices] == ["合法提醒"]

    stored_good = store.get_trigger(good_trigger.id)
    assert stored_good is not None and stored_good.status is TriggerStatus.PROCESSED
    # 指向丢失定义的过期触发被取消，不派发。
    ghost = store.get_trigger("trg_ghost")
    assert ghost is not None
    assert ghost.status is TriggerStatus.CANCELLED
    assert ghost.detail == "stale_trigger"
    assert store.get_trigger("trg_bad_status") is None
    assert store.get_trigger("trg_bad_naive") is None
    assert len(notices) == 1


async def test_t03_14_corrupt_legacy_reminders_fails_closed(tmp_path: Path) -> None:
    legacy = tmp_path / "reminders.json"
    legacy.write_text("{ broken legacy", encoding="utf-8")
    store = SchedulerStore(
        *_paths(tmp_path), legacy_reminders_path=legacy, clock=FrozenClock(start=START)
    )
    with pytest.raises(SchedulerStateError):
        store.load()


# ---------------------------------------------------------------- 有界保留


async def test_history_retention_prunes_oldest_terminal_records_and_dedupe(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(start=START)
    schedules_path, triggers_path = _paths(tmp_path)
    store = SchedulerStore(
        schedules_path,
        triggers_path,
        legacy_reminders_path=tmp_path / "reminders.json",
        clock=clock,
        max_history=3,
    )
    engine = UnifiedScheduler(store, TypedEventBus(), clock=clock, interval_s=9999)
    definition = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=ScheduleTiming(
            type=ScheduleType.FIXED_INTERVAL,
            first_fire_at=START,
            interval_seconds=60.0,
        ),
        schedule_id="sch_retention",
    )

    keys: list[str] = []
    for index in range(5):
        occurrence = START + timedelta(minutes=index)
        record = build_trigger_record(
            definition,
            scheduled_for=occurrence,
            fired_at=occurrence,
            reason=TriggerReason.SCHEDULED,
            fire_count=index + 1,
        )
        stored, created = store.record_trigger(record)
        assert created is True
        store.confirm_trigger(stored.id, now=occurrence)
        keys.append(stored.dedupe_key)

    remaining = store.list_triggers(schedule_id="sch_retention")
    assert len(remaining) == 3, "终态历史不得超过 max_history"
    assert [t.scheduled_for for t in remaining] == [
        START + timedelta(minutes=2),
        START + timedelta(minutes=3),
        START + timedelta(minutes=4),
    ]
    # 被淘汰终态记录的 dedupe 索引同步清理，磁盘与内存一致。
    assert store.find_trigger_by_dedupe(keys[0]) is None
    assert store.find_trigger_by_dedupe(keys[-1]) is not None
    assert len(_read_json(triggers_path)) == 3
    # 被淘汰的同一计划时刻再次记录会被视为新记录（历史有界，不无限累积）。
    re_record, recreated = store.record_trigger(
        build_trigger_record(
            definition,
            scheduled_for=START,
            fired_at=START,
            reason=TriggerReason.SCHEDULED,
            fire_count=1,
        )
    )
    assert recreated is True
    assert re_record.scheduled_for == START


async def test_pending_retention_marks_oldest_superseded(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    schedules_path, triggers_path = _paths(tmp_path)
    store = SchedulerStore(
        schedules_path,
        triggers_path,
        legacy_reminders_path=tmp_path / "reminders.json",
        clock=clock,
        max_pending_per_schedule=2,
    )
    engine = UnifiedScheduler(store, TypedEventBus(), clock=clock, interval_s=9999)
    definition = engine.create_schedule(
        kind=ScheduleKind.TASK,
        timing=ScheduleTiming(
            type=ScheduleType.FIXED_INTERVAL,
            first_fire_at=START + timedelta(seconds=60),
            interval_seconds=60.0,
        ),
        missed_policy=MissedPolicy.CATCH_UP,
        catch_up_limit=5,
        schedule_id="sch_pending_bound",
    )
    assert definition.catch_up_limit == 5

    clock.advance(300)
    created = await engine.tick()
    assert created == 5

    all_triggers = store.list_triggers(schedule_id="sch_pending_bound")
    pending = [t for t in all_triggers if t.status is TriggerStatus.PENDING]
    skipped = [t for t in all_triggers if t.status is TriggerStatus.SKIPPED]
    assert len(pending) == 2
    assert [t.scheduled_for for t in pending] == [
        START + timedelta(seconds=240),
        START + timedelta(seconds=300),
    ]
    assert len(skipped) == 3
    assert all(t.detail == "superseded_by_retention" for t in skipped)
    # 定义推进仍按完整到期窗口（未因保留策略漏推进 fire_count/next_fire）。
    advanced = store.get_schedule("sch_pending_bound")
    assert advanced is not None
    assert advanced.fire_count == 5
    assert advanced.next_fire_at == START + timedelta(seconds=360)
    assert len(_read_json(triggers_path)) == 5

    # 剩余 PENDING 可继续显式确认。
    for trigger in pending:
        confirmed = store.confirm_trigger(trigger.id, now=clock.now())
        assert confirmed.status is TriggerStatus.PROCESSED
    assert store.list_triggers(schedule_id="sch_pending_bound", status=TriggerStatus.PENDING) == []


def test_unused_trigger_record_validation_guard() -> None:
    # 触发记录 schema 严格：未知字段、无时区时间都拒绝。
    with pytest.raises(ValidationError):
        TriggerRecord(
            id="t1",
            dedupe_key="k",
            schedule_id="s",
            schedule_version=1,
            schedule_kind=ScheduleKind.TASK,
            scheduled_for=datetime(2026, 12, 12, 8, 0),
            fired_at=START,
        )
    assert dedupe_key_for("s", 1, START).startswith("s|v1|")
