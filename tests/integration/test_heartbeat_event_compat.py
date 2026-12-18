"""TASK-06 CHECK-03：事件消费者兼容性（Proactive / Heartbeat 开关组合 + EVENT / COMBINED 任务）。

**测试边界**：受控时钟 `FrozenClock` + 脚本化 `FakeLlm`，不访问真实模型与网络；
事件经真实 `EventEngine.publish/tick` 与 `UnifiedScheduler.tick` 消费，覆盖真实
调度器消费者注册与认领过滤逻辑。

覆盖矩阵：
1. Proactive 开 + Heartbeat 开：已绑定事件进入心跳任务、未绑定事件委托 Proactive，
   REMINDER / TASK / 未认领 HEARTBEAT 调度类型不受影响；
2. Proactive 关 + Heartbeat 开 + 无事件型任务：无关事件保持 PENDING；
3. Proactive 关 + Heartbeat 开 + EVENT 任务：只认领绑定事件，无关事件保持 PENDING；
   非事件模式任务即使被事件规则绑定也不会被唤醒（mode_not_event_capable）；
4. Proactive 关 + Heartbeat 开 + COMBINED 任务：事件与定时共存，不重复检查；
5. Heartbeat 关 + Proactive 开：Proactive 保留事件 / TASK / 未认领 HEARTBEAT 消费者；
6. 两者均关：无事件消费者，无关事件保持 PENDING，REMINDER 正常；
7. 存在事件型任务时重启后端（新 Runtime 同 data_dir）：消费者随持久化任务恢复；
8. 最后一个事件型任务暂停 / 恢复 / 取消后的消费者行为，以及重启后的保持。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.runtime.heartbeat.contracts import CheckRecord, CheckStatus
from universal_agent.agent.runtime.heartbeat.store import HeartbeatStore
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.platform.events import ExternalEvent, TriggerRule
from universal_agent.platform.infrastructure.scheduler.contracts import (
    EVENT_NOTICE,
    ScheduleKind,
    ScheduleTiming,
    ScheduleType,
    TriggerOrigin,
    TriggerRecord,
    TriggerStatus,
)
from universal_agent.security.policy.permission import PermissionMode

START = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
SELECTION = ModelSelection(provider="fake", model="m")


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    data = tmp_path / ".ua"
    base: dict[str, Any] = {
        "workspace": tmp_path,
        "env_file": tmp_path / ".env",
        "data_dir": data,
        "skills_dir": data / "skills",
        "memory_file": data / "memory.jsonl",
        "permission": PermissionMode.ALLOW,
        "task_driver": False,
        "heartbeat_enabled": True,
        "proactive_enabled": False,
        "heartbeat_min_interval_s": 5.0,
        "heartbeat_max_interval_s": 3600.0,
        "heartbeat_default_interval_s": 10.0,
        "heartbeat_max_check_duration_s": 5.0,
        "heartbeat_max_tokens_per_check": 1000,
        "heartbeat_max_tokens_per_day": 5000,
        "heartbeat_max_checks_per_day": 10,
        "heartbeat_max_concurrent_checks": 1,
        "heartbeat_notification_daily_limit": 2,
        "heartbeat_notification_cooldown_s": 60.0,
        "heartbeat_dnd_start": None,
        "heartbeat_dnd_end": None,
        "heartbeat_timezone": "UTC",
    }
    base.update(overrides)
    return Settings(**base)


@asynccontextmanager
async def _runtime(tmp_path: Path, *, clock: FrozenClock, settings: Settings | None = None):
    config = settings or _settings(tmp_path)
    registry = LlmRegistry()
    llm = FakeLlm([])
    registry.register(llm, name="fake", make_default=SELECTION)
    rt = await Runtime.create(config, llm=registry, clock=clock)
    try:
        yield rt, llm, config
    finally:
        await rt.close()


def _event(
    *,
    event_id: str,
    event_type: str = "device.offline",
    at: datetime = START,
) -> ExternalEvent:
    return ExternalEvent(
        event_id=event_id,
        event_type=event_type,
        source="test.sensor",
        subject="sensor.demo",
        occurred_at=at,
        received_at=at,
        scope="local",
        payload={"available": False},
    )


def _rule(
    rule_id: str,
    event_type: str = "device.offline",
    *,
    intent: str = "heartbeat_check",
    task_id: str | None = None,
) -> TriggerRule:
    extra: dict[str, Any] = {}
    if task_id is not None:
        extra["intent_payload"] = {"heartbeat_task_id": task_id}
    return TriggerRule(
        id=rule_id,
        event_types=(event_type,),
        intent=intent,
        created_at=START,
        updated_at=START,
        **extra,
    )


def _event_triggers(rt: Runtime) -> list[TriggerRecord]:
    return rt.scheduler.list_triggers(origin=TriggerOrigin.EVENT)


async def _publish_and_tick(rt: Runtime, event: ExternalEvent) -> None:
    await rt.events.publish(event)
    assert await rt.events.tick() == 1
    await rt.scheduler.tick()


def _trigger_by_id(rt: Runtime, trigger_id: str) -> TriggerRecord:
    for trigger in rt.scheduler.list_triggers():
        if trigger.id == trigger_id:
            return trigger
    raise AssertionError(f"trigger not found: {trigger_id}")


async def test_check03_01_proactive_on_heartbeat_on_claims_bound_and_delegates_rest(
    tmp_path: Path,
) -> None:
    """1. Proactive 开 + Heartbeat 开：绑定事件进心跳、未绑定委托 Proactive，其他类型不受影响。"""
    directory = tmp_path / "on"
    directory.mkdir()
    settings = _settings(directory, proactive_enabled=True)
    clock = FrozenClock(START)
    async with _runtime(directory, clock=clock, settings=settings) as (rt, llm, _cfg):
        assert rt.proactive is not None
        llm._script[:] = [text_stream("事件触发心跳检查")]
        task = await rt.heartbeat.create_task(
            title="事件型心跳",
            objective="关注设备离线",
            exploration_directions=["检查"],
            schedule_mode="event",
        )
        rt.events.add_rule(_rule("rule_bound", "device.offline", task_id=task.task_id))
        await _publish_and_tick(rt, _event(event_id="evt_bound"))
        triggers = _event_triggers(rt)
        assert len(triggers) == 1
        assert triggers[0].status is TriggerStatus.PROCESSED
        assert (triggers[0].detail or "").startswith("check:completed:")
        assert llm.calls == 1
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["history"][0]["trigger_origin"] == "event"

        # 未绑定心跳任务的事件：保持 TASK-05 行为，委托 Proactive（规则决策，不调模型）。
        rt.events.add_rule(_rule("rule_unbound", "sensor.unbound", intent="notify_unbound"))
        await _publish_and_tick(rt, _event(event_id="evt_unbound", event_type="sensor.unbound"))
        event_triggers = _event_triggers(rt)
        assert len(event_triggers) == 2
        unbound = next(t for t in event_triggers if t.id != triggers[0].id)
        assert unbound.status is TriggerStatus.PROCESSED
        assert (unbound.detail or "").startswith("decision:")
        assert llm.calls == 1, "规则路径不调用模型"

        # TASK 调度：仍由 Proactive 消费者处理。
        task_schedule = rt.scheduler.create_schedule(
            kind=ScheduleKind.TASK,
            timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(seconds=10)),
            payload={"intent": "notify_task_due", "text": "任务到期"},
        )
        # 未认领的 HEARTBEAT 调度：心跳服务委托回 Proactive。
        heartbeat_schedule = rt.scheduler.create_schedule(
            kind=ScheduleKind.HEARTBEAT,
            timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(seconds=10)),
            payload={"intent": "notify_heartbeat", "message": "旧心跳触发"},
        )
        notices: list[Any] = []

        async def on_notice(payload: Any) -> None:
            notices.append(payload)

        rt.notice_bus.on(EVENT_NOTICE, on_notice)
        reminder = rt.scheduler.create_schedule(
            kind=ScheduleKind.REMINDER,
            timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(seconds=10)),
            payload={"text": "提醒"},
        )
        clock.advance(10)
        await rt.scheduler.tick()
        assert llm.calls == 1, "非心跳调度类型不得唤醒心跳模型"
        for schedule, expect in (
            (task_schedule, "TASK"),
            (heartbeat_schedule, "HEARTBEAT"),
        ):
            rows = rt.scheduler.list_triggers(schedule_id=schedule.id)
            assert len(rows) == 1, expect
            assert rows[0].status is TriggerStatus.PROCESSED
            assert (rows[0].detail or "").startswith("decision:"), expect
        reminder_rows = rt.scheduler.list_triggers(schedule_id=reminder.id)
        assert len(reminder_rows) == 1
        assert reminder_rows[0].status is TriggerStatus.PROCESSED
        assert reminder_rows[0].detail == "notice_emitted"
        assert len(notices) == 1


async def test_check03_02_proactive_off_no_event_task_unclaimed_event_stays_pending(
    tmp_path: Path,
) -> None:
    """2. Proactive 关 + Heartbeat 开 + 无事件型任务：无关事件保持 PENDING。"""
    clock = FrozenClock(START)
    async with _runtime(tmp_path, clock=clock, settings=_settings(tmp_path)) as (rt, llm, _cfg):
        assert rt.proactive is None
        rt.events.add_rule(_rule("rule_unclaimed", "device.offline", intent="notify"))
        await _publish_and_tick(rt, _event(event_id="evt_unclaimed"))
        triggers = _event_triggers(rt)
        assert len(triggers) == 1
        assert triggers[0].status is TriggerStatus.PENDING
        assert llm.calls == 0

        # TASK 调度无合法消费者：保持 PENDING（TASK 不影响）。
        task_schedule = rt.scheduler.create_schedule(
            kind=ScheduleKind.TASK,
            timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(seconds=5)),
            payload={"intent": "notify_task_due"},
        )
        notices: list[Any] = []

        async def on_notice(payload: Any) -> None:
            notices.append(payload)

        rt.notice_bus.on(EVENT_NOTICE, on_notice)
        reminder = rt.scheduler.create_schedule(
            kind=ScheduleKind.REMINDER,
            timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(seconds=5)),
            payload={"text": "提醒"},
        )
        clock.advance(5)
        await rt.scheduler.tick()
        task_rows = rt.scheduler.list_triggers(schedule_id=task_schedule.id)
        assert len(task_rows) == 1 and task_rows[0].status is TriggerStatus.PENDING
        reminder_rows = rt.scheduler.list_triggers(schedule_id=reminder.id)
        assert len(reminder_rows) == 1
        assert reminder_rows[0].status is TriggerStatus.PROCESSED
        assert reminder_rows[0].detail == "notice_emitted"
        assert len(notices) == 1
        assert llm.calls == 0


async def test_check03_03_proactive_off_event_task_claims_only_bound_events(tmp_path: Path) -> None:
    """3. Proactive 关 + EVENT 任务：绑定事件进入对应任务，无关事件保持 PENDING。"""
    clock = FrozenClock(START)
    async with _runtime(tmp_path, clock=clock, settings=_settings(tmp_path)) as (rt, llm, _cfg):
        llm._script[:] = [text_stream("事件触发的心跳检查")]
        task = await rt.heartbeat.create_task(
            title="事件型心跳",
            objective="关注设备离线",
            exploration_directions=["检查"],
            schedule_mode="event",
        )
        rt.events.add_rule(_rule("rule_bound", "device.offline", task_id=task.task_id))
        rt.events.add_rule(_rule("rule_noise", "sensor.noise", intent="notify_noise"))
        await _publish_and_tick(rt, _event(event_id="evt_bound"))
        await _publish_and_tick(rt, _event(event_id="evt_noise", event_type="sensor.noise"))
        triggers = _event_triggers(rt)
        assert len(triggers) == 2
        bound = [t for t in triggers if (t.detail or "").startswith("check:")]
        assert len(bound) == 1
        assert bound[0].status is TriggerStatus.PROCESSED
        pending = [t for t in triggers if t.id != bound[0].id]
        assert pending[0].status is TriggerStatus.PENDING, "无关事件必须保持 PENDING 不得被吞掉"
        assert llm.calls == 1
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["history"][0]["status"] == "completed"
        assert detail["history"][0]["trigger_origin"] == "event"


async def test_check03_03b_non_event_mode_task_rejects_bound_event(tmp_path: Path) -> None:
    """3b. 非事件模式（fixed/idle/agent）任务被事件规则绑定也不得被事件唤醒模型。

    无事件型任务时服务器不注册事件消费者，无关事件保持 PENDING；存在事件型任务
    （消费者已注册）时，绑定到 fixed 任务的事件被认领后以 mode_not_event_capable
    跳过，不调用模型。
    """
    clock = FrozenClock(START)
    async with _runtime(tmp_path, clock=clock, settings=_settings(tmp_path)) as (rt, llm, _cfg):
        fixed = await rt.heartbeat.create_task(
            title="固定周期",
            objective="观察",
            schedule_mode="fixed",
            interval_seconds=60.0,
        )
        rt.events.add_rule(_rule("rule_fixed", "device.offline", task_id=fixed.task_id))
        await _publish_and_tick(rt, _event(event_id="evt_fixed"))
        triggers = _event_triggers(rt)
        assert len(triggers) == 1
        assert triggers[0].status is TriggerStatus.PENDING, "无事件消费者时保持 PENDING"
        assert llm.calls == 0

        # 创建事件型任务后事件消费者（带认领过滤）注册；fixed 任务绑定事件被拒绝消费。
        await rt.heartbeat.create_task(
            title="事件任务",
            objective="观察事件",
            schedule_mode="event",
        )
        await _publish_and_tick(rt, _event(event_id="evt_fixed_2"))
        new_rows = [t for t in _event_triggers(rt) if t.id != triggers[0].id]
        assert len(new_rows) == 1
        assert new_rows[0].status is TriggerStatus.SKIPPED
        assert new_rows[0].detail == "mode_not_event_capable"
        assert llm.calls == 0
        detail = rt.heartbeat.describe_task(fixed.task_id)
        assert detail is not None
        assert detail["history"] == []


async def test_check03_04_proactive_off_combined_task_event_and_schedule_no_duplicate(
    tmp_path: Path,
) -> None:
    """4. Proactive 关 + COMBINED 任务：事件与定时共存，最小间隔防重复检查。"""
    clock = FrozenClock(START)
    directory = tmp_path
    settings = _settings(
        directory, heartbeat_min_interval_s=60.0, heartbeat_default_interval_s=60.0
    )
    async with _runtime(directory, clock=clock, settings=settings) as (rt, llm, _cfg):
        llm._script[:] = [text_stream("事件触发检查"), text_stream("补排后的定时检查")]
        task = await rt.heartbeat.create_task(
            title="事件与定时共存",
            objective="关注设备离线",
            schedule_mode="combined",
            interval_seconds=60.0,
        )
        rt.events.add_rule(_rule("rule_combined", "device.offline", task_id=task.task_id))
        rt.events.add_rule(_rule("rule_noise", "sensor.noise", intent="notify_noise"))
        clock.advance(55)
        await _publish_and_tick(rt, _event(event_id="evt_combined", at=clock.now()))
        assert llm.calls == 1
        await _publish_and_tick(rt, _event(event_id="evt_noise", event_type="sensor.noise"))
        noise_rows = [t for t in _event_triggers(rt) if t.status is TriggerStatus.PENDING]
        assert len(noise_rows) == 1
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert len(detail["history"]) == 1
        assert detail["history"][0]["trigger_origin"] == "event"
        next_check = datetime.fromisoformat(detail["task"]["next_check_at"])
        assert next_check == START + timedelta(seconds=60)

        # 定时到期（距上次检查 5s < 最小间隔 60s）：跳过并补排，不重复调模型。
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 1
        detail2 = rt.heartbeat.describe_task(task.task_id)
        assert detail2 is not None
        assert len(detail2["history"]) == 1
        next_check2 = datetime.fromisoformat(detail2["task"]["next_check_at"])
        assert next_check2 == START + timedelta(seconds=120)

        clock.advance(60)
        await rt.scheduler.tick()
        assert llm.calls == 2
        detail3 = rt.heartbeat.describe_task(task.task_id)
        assert detail3 is not None
        assert len(detail3["history"]) == 2
        assert detail3["history"][0]["trigger_origin"] == "schedule"


async def test_check03_05_heartbeat_disabled_proactive_on_keeps_proactive_consumers(
    tmp_path: Path,
) -> None:
    """5. Heartbeat 关 + Proactive 开：Proactive 保留事件 / TASK / 未认领 HEARTBEAT 消费者。"""
    clock = FrozenClock(START)
    settings = _settings(tmp_path, heartbeat_enabled=False, proactive_enabled=True)
    async with _runtime(tmp_path, clock=clock, settings=settings) as (rt, llm, _cfg):
        assert rt.proactive is not None
        assert rt.heartbeat.config.enabled is False
        rt.events.add_rule(_rule("rule_proactive", "device.offline", intent="notify_offline"))
        await _publish_and_tick(rt, _event(event_id="evt_proactive"))
        triggers = _event_triggers(rt)
        assert len(triggers) == 1
        assert triggers[0].status is TriggerStatus.PROCESSED
        assert (triggers[0].detail or "").startswith("decision:")
        assert llm.calls == 0

        task_schedule = rt.scheduler.create_schedule(
            kind=ScheduleKind.TASK,
            timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(seconds=5)),
            payload={"intent": "notify_task_due", "text": "任务到期"},
        )
        heartbeat_schedule = rt.scheduler.create_schedule(
            kind=ScheduleKind.HEARTBEAT,
            timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(seconds=5)),
            payload={"intent": "notify_heartbeat", "message": "旧心跳"},
        )
        # 关闭心跳时创建的任务不会挂载定时调度，不会唤醒模型。
        task = await rt.heartbeat.create_task(
            title="关闭心跳", objective="观察", schedule_mode="fixed", interval_seconds=5.0
        )
        assert task.schedule_id is None
        clock.advance(5)
        await rt.scheduler.tick()
        for schedule, label in ((task_schedule, "TASK"), (heartbeat_schedule, "HEARTBEAT")):
            rows = rt.scheduler.list_triggers(schedule_id=schedule.id)
            assert len(rows) == 1, label
            assert rows[0].status is TriggerStatus.PROCESSED, label
            assert (rows[0].detail or "").startswith("decision:"), label
        assert llm.calls == 0
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["history"] == []


async def test_check03_06_both_disabled_no_event_consumer_and_reminder_works(
    tmp_path: Path,
) -> None:
    """6. 两者均关：无事件消费者，无关事件保持 PENDING，REMINDER 正常。"""
    clock = FrozenClock(START)
    settings = _settings(tmp_path, heartbeat_enabled=False, proactive_enabled=False)
    async with _runtime(tmp_path, clock=clock, settings=settings) as (rt, llm, _cfg):
        assert rt.proactive is None
        rt.events.add_rule(_rule("rule_any", "device.offline", intent="notify"))
        await _publish_and_tick(rt, _event(event_id="evt_any"))
        triggers = _event_triggers(rt)
        assert len(triggers) == 1
        assert triggers[0].status is TriggerStatus.PENDING

        task_schedule = rt.scheduler.create_schedule(
            kind=ScheduleKind.TASK,
            timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(seconds=5)),
            payload={"intent": "notify_task_due"},
        )
        notices: list[Any] = []

        async def on_notice(payload: Any) -> None:
            notices.append(payload)

        rt.notice_bus.on(EVENT_NOTICE, on_notice)
        reminder = rt.scheduler.create_schedule(
            kind=ScheduleKind.REMINDER,
            timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(seconds=5)),
            payload={"text": "提醒"},
        )
        clock.advance(5)
        await rt.scheduler.tick()
        rows = rt.scheduler.list_triggers(schedule_id=task_schedule.id)
        assert rows[0].status is TriggerStatus.PENDING
        reminder_rows = rt.scheduler.list_triggers(schedule_id=reminder.id)
        assert reminder_rows[0].status is TriggerStatus.PROCESSED
        assert reminder_rows[0].detail == "notice_emitted"
        assert len(notices) == 1
        assert llm.calls == 0


async def test_check03_07_restart_restores_event_consumer_for_persisted_event_task(
    tmp_path: Path,
) -> None:
    """7. 存在事件型任务时重启后端：事件消费者随持久化任务恢复，绑定事件仍可消费。"""
    directory = tmp_path / "restart"
    directory.mkdir()
    settings = _settings(directory, proactive_enabled=False)
    clock1 = FrozenClock(START)
    registry1 = LlmRegistry()
    llm1 = FakeLlm([])
    registry1.register(llm1, name="fake", make_default=SELECTION)
    rt1 = await Runtime.create(settings, llm=registry1, clock=clock1)
    try:
        task = await rt1.heartbeat.create_task(
            title="重启后仍可事件触发",
            objective="关注设备离线",
            exploration_directions=["检查"],
            schedule_mode="event",
        )
        rt1.events.add_rule(_rule("rule_persisted", "device.offline", task_id=task.task_id))
    finally:
        await rt1.close()

    # 重启（新 Runtime 同 data_dir）：启动恢复不调模型，但必须恢复事件消费者。
    clock2 = FrozenClock(START)
    registry2 = LlmRegistry()
    llm2 = FakeLlm([text_stream("重启后事件检查")])
    registry2.register(llm2, name="fake", make_default=SELECTION)
    rt2 = await Runtime.create(
        _settings(directory, proactive_enabled=False), llm=registry2, clock=clock2
    )
    try:
        assert llm2.calls == 0
        rt2.events.add_rule(_rule("rule_unrelated", "sensor.noise", intent="notify_noise"))
        await _publish_and_tick(rt2, _event(event_id="evt_after_restart"))
        await _publish_and_tick(
            rt2, _event(event_id="evt_noise_restart", event_type="sensor.noise")
        )
        triggers = _event_triggers(rt2)
        processed = [t for t in triggers if (t.detail or "").startswith("check:")]
        assert len(processed) == 1
        assert processed[0].status is TriggerStatus.PROCESSED
        pending = [t for t in triggers if t.id != processed[0].id]
        assert len(pending) == 1 and pending[0].status is TriggerStatus.PENDING
        assert llm2.calls == 1
        detail = rt2.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["history"][0]["status"] == "completed"
        assert detail["history"][0]["trigger_origin"] == "event"
    finally:
        await rt2.close()


async def test_check03_08_last_event_task_paused_resumed_cancelled_and_restart(
    tmp_path: Path,
) -> None:
    """8. 最后一个事件型任务暂停 / 恢复 / 取消后的消费者行为，以及重启后的保持。"""
    directory = tmp_path / "lifecycle"
    directory.mkdir()
    settings = _settings(directory, proactive_enabled=False)
    clock = FrozenClock(START)
    registry = LlmRegistry()
    llm = FakeLlm([text_stream("恢复后的事件检查")])
    registry.register(llm, name="fake", make_default=SELECTION)
    rt = await Runtime.create(settings, llm=registry, clock=clock)
    task_id: str
    try:
        task = await rt.heartbeat.create_task(
            title="事件型生命周期",
            objective="关注设备离线",
            exploration_directions=["检查"],
            schedule_mode="event",
        )
        task_id = task.task_id
        rt.events.add_rule(_rule("rule_bound", "device.offline", task_id=task_id))
        rt.events.add_rule(_rule("rule_unrelated", "sensor.noise", intent="notify_noise"))

        paused = await rt.heartbeat.pause_task(task_id, actor="user", reason="用户暂停")
        assert paused.status.value == "paused"
        await _publish_and_tick(rt, _event(event_id="evt_paused"))
        triggers = _event_triggers(rt)
        assert len(triggers) == 1
        assert triggers[0].status is TriggerStatus.CANCELLED
        assert triggers[0].detail == "task_paused"
        assert llm.calls == 0, "暂停任务不得被绑定事件唤醒"

        await _publish_and_tick(rt, _event(event_id="evt_noise_paused", event_type="sensor.noise"))
        noise = next(t for t in _event_triggers(rt) if t.id != triggers[0].id)
        assert noise.status is TriggerStatus.PENDING

        resumed = await rt.heartbeat.resume_task(task_id, actor="user", reason="用户恢复")
        assert resumed.status.value == "active"
        await _publish_and_tick(rt, _event(event_id="evt_resumed"))
        resumed_trigger = next(
            t for t in _event_triggers(rt) if t.id not in {triggers[0].id, noise.id}
        )
        assert resumed_trigger.status is TriggerStatus.PROCESSED
        assert (resumed_trigger.detail or "").startswith("check:completed:")
        assert llm.calls == 1

        cancelled = await rt.heartbeat.cancel_task(task_id, actor="user", reason="用户取消")
        assert cancelled.status.value == "cancelled"
        await _publish_and_tick(rt, _event(event_id="evt_cancelled"))
        all_triggers = _event_triggers(rt)
        known = {triggers[0].id, noise.id, resumed_trigger.id}
        latest = next(t for t in all_triggers if t.id not in known)
        assert latest.status is TriggerStatus.CANCELLED
        assert latest.detail == "task_cancelled"
        assert llm.calls == 1, "取消任务不得被绑定事件唤醒"

        await _publish_and_tick(
            rt, _event(event_id="evt_noise_cancelled", event_type="sensor.noise")
        )
        noise_after = [t for t in _event_triggers(rt) if t.status is TriggerStatus.PENDING]
        assert len(noise_after) >= 1
    finally:
        await rt.close()

    # 重启：已取消事件任务不复活、不调模型；消费者仍只认领绑定事件且返回取消终态。
    clock2 = FrozenClock(START)
    registry2 = LlmRegistry()
    llm2 = FakeLlm([])
    registry2.register(llm2, name="fake", make_default=SELECTION)
    rt2 = await Runtime.create(
        _settings(directory, proactive_enabled=False), llm=registry2, clock=clock2
    )
    try:
        assert llm2.calls == 0
        old_ids = {t.id for t in _event_triggers(rt2)}
        await _publish_and_tick(rt2, _event(event_id="evt_after_cancel_restart"))
        new_triggers = [t for t in _event_triggers(rt2) if t.id not in old_ids]
        assert len(new_triggers) == 1
        assert new_triggers[0].status is TriggerStatus.CANCELLED
        assert new_triggers[0].detail == "task_cancelled"
        assert llm2.calls == 0
        detail = rt2.heartbeat.describe_task(task_id)
        assert detail is not None
        assert detail["status"] == "cancelled"
    finally:
        await rt2.close()


def test_heartbeat_store_load_only_marks_running_interrupted_when_recovering(
    tmp_path: Path,
) -> None:
    """回归：普通 load() 不得把并发中仍在 RUNNING 的检查误标为 INTERRUPTED。"""
    clock = FrozenClock(START)
    root = tmp_path / "heartbeat"
    store = HeartbeatStore(root, clock=clock)
    store.add_check(
        CheckRecord(
            check_id="chk_0000aa01",
            task_id="hb_0000aa01",
            status=CheckStatus.RUNNING,
            started_at=START,
        )
    )
    # 模拟另一处并发读取/状态刷新：普通 load 不改写 RUNNING。
    reader = HeartbeatStore(root, clock=clock)
    reader.load()
    current = reader.get_check("chk_0000aa01")
    assert current is not None and current.status is CheckStatus.RUNNING
    # 启动恢复显式开启后才把上个进程遗留的 RUNNING 标为 INTERRUPTED。
    recovering = HeartbeatStore(root, clock=clock)
    recovering.load(recover_interrupted=True)
    recovered = recovering.get_check("chk_0000aa01")
    assert recovered is not None and recovered.status is CheckStatus.INTERRUPTED
