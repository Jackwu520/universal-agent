"""TASK-04 集成测试：外部事件接入、规则匹配、去重/冷却/限流、恢复与安全边界。

覆盖验收项：T04-01、T04-03..T04-17（端到端事件生产→接收→匹配→持久化触发证据见
`test_t04_01_03_04_home_bridge_end_to_end` 与 Runtime 装配测试；真实后端重启恢复见
`tests/e2e/test_backend_process.py` 的 T04-12/13 用例）。
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

import universal_agent.platform.events.service as service_module
from fakes.fake_llm import FakeLlm
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.extensions.worlds.home import HomeEventBridge, MockHomeStore
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.bootstrap.lifecycle import LifecycleState
from universal_agent.platform.configuration.config import Settings
from universal_agent.platform.events import (
    Condition,
    EventConflictError,
    EventQueueFullError,
    EventStateError,
    EventStore,
    EventTriggerService,
    ExternalEvent,
    PublishStatus,
    RateLimit,
    RuleStatus,
    TriggerRule,
    event_content_hash,
)
from universal_agent.platform.events.contracts import (
    EVENT_EXTERNAL,
    build_event_trigger_record,
)
from universal_agent.platform.events.store import (
    EventLifecycleStatus,
    StoredEvent,
    rule_state_key,
)
from universal_agent.platform.infrastructure.scheduler.contracts import (
    EVENT_NOTICE,
    ScheduleKind,
    ScheduleTiming,
    ScheduleType,
    TriggerOrigin,
    TriggerReason,
    TriggerStatus,
    event_dedupe_key_for,
    event_trigger_id_for,
)
from universal_agent.platform.infrastructure.scheduler.engine import UnifiedScheduler
from universal_agent.platform.infrastructure.scheduler.store import SchedulerStore
from universal_agent.security.policy.permission import PermissionMode

START = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
SELECTION = ModelSelection(provider="fake", model="m")


def _event(
    event_id: str = "evt_1",
    event_type: str = "device.offline",
    *,
    source: str = "home.mock",
    subject: str | None = "light.living_room_main",
    at: datetime | None = None,
    payload: dict | None = None,
    scope: str = "local",
    correlation_id: str | None = None,
) -> ExternalEvent:
    moment = at or START
    return ExternalEvent(
        event_id=event_id,
        event_type=event_type,
        source=source,
        subject=subject,
        occurred_at=moment,
        received_at=moment,
        scope=scope,
        payload=payload or {},
        correlation_id=correlation_id,
    )


def _rule(
    rule_id: str = "rule_offline",
    *,
    event_types: tuple[str, ...] = ("device.offline",),
    now: datetime | None = None,
    **overrides,
) -> TriggerRule:
    moment = now or START
    data = {
        "id": rule_id,
        "event_types": tuple(event_types),
        "intent": "notify_device_offline",
        "created_at": moment,
        "updated_at": moment,
    }
    data.update(overrides)
    return TriggerRule(**data)


def _service(
    tmp_path: Path,
    *,
    clock,
    max_events: int = 100,
    max_pending_events: int = 50,
    max_events_per_tick: int = 100,
    max_history: int = 1000,
    max_pending_per_schedule: int = 200,
    fault_hook=None,
):
    store = EventStore(
        tmp_path / "events",
        clock=clock,
        max_events=max_events,
        max_pending_events=max_pending_events,
    )
    trigger_store = SchedulerStore(
        tmp_path / "scheduler" / "schedules.json",
        tmp_path / "scheduler" / "triggers.json",
        clock=clock,
        max_history=max_history,
        max_pending_per_schedule=max_pending_per_schedule,
    )
    bus = TypedEventBus()
    service = EventTriggerService(
        store,
        trigger_store,
        bus,
        clock=clock,
        interval_s=0.05,
        max_events_per_tick=max_events_per_tick,
        fault_hook=fault_hook,
    )
    return service, store, trigger_store, bus


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _files_under(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return [path for path in root.rglob("*") if path.is_file()]


async def _wait_async(predicate, *, what: str, wait_seconds: float = 3.0):
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


# ---------------------------------------------------------------- 端到端生产闭环


async def test_t04_01_03_04_home_bridge_end_to_end(tmp_path: Path) -> None:
    """可控事件生产者（HomeEventBridge + MockHomeStore）→ 契约校验 → 持久化 →
    规则匹配 → 统一触发记录落盘（端到端闭环证据）。"""
    clock = FrozenClock(START)
    service, store, _trigger_store, _bus = _service(tmp_path, clock=clock)
    offline_condition = Condition.model_validate(
        {
            "op": "all",
            "conditions": [
                {"op": "eq", "field": "payload.available", "value": False},
                {"op": "exists", "field": "payload.entity_id"},
            ],
        }
    )
    service.add_rule(
        _rule(
            "rule_offline",
            event_types=("device.offline",),
            sources=("home.mock",),
            subjects=("light.living_room_main",),
            condition=offline_condition,
        )
    )
    service.add_rule(
        _rule(
            "rule_sensor_high",
            event_types=("sensor.threshold_changed",),
            subjects=("sensor.living_room_temperature",),
            condition=Condition.model_validate(
                {"op": "gt", "field": "payload.value", "value": 26.0}
            ),
            intent="notify_temperature_high",
        )
    )
    mock = MockHomeStore()
    bridge = HomeEventBridge(
        mock,
        service,
        clock=clock,
        temperature_thresholds={"sensor.living_room_temperature": 26.0},
    )
    assert bridge.simulated is True, "mock 事件生产者必须明确标注模拟性质"
    assert bridge.source == "home.mock"
    assert await bridge.sync() == [], "初始基线不应产生事件"

    mock.set_available("light.living_room_main", False)
    results = await bridge.sync()
    assert len(results) == 1
    assert results[0].created is True
    published_event = results[0].event
    assert published_event.event_type == "device.offline"
    assert published_event.source == "home.mock"
    assert published_event.subject == "light.living_room_main"
    assert published_event.scope == "local"
    assert published_event.payload["entity_id"] == "light.living_room_main"
    assert published_event.payload["available"] is False
    assert published_event.payload["name"]
    assert published_event.event_id.startswith("evt_")
    assert await bridge.sync() == [], "状态未再变化时不应重复发布"

    stored = store.get_event(published_event.event_id)
    assert stored is not None and stored.status is EventLifecycleStatus.PENDING

    created = await service.tick()
    assert created == 1
    triggers = service.list_triggers(rule_id="rule_offline")
    assert len(triggers) == 1
    trigger = triggers[0]
    assert trigger.origin is TriggerOrigin.EVENT
    assert trigger.trigger_reason is TriggerReason.EVENT_MATCH
    assert trigger.status is TriggerStatus.PENDING
    assert trigger.id == event_trigger_id_for(published_event.event_id, "rule_offline", 1)
    assert trigger.dedupe_key == event_dedupe_key_for(published_event.event_id, "rule_offline", 1)
    assert trigger.event_id == published_event.event_id
    assert trigger.event_type == "device.offline"
    assert trigger.rule_id == "rule_offline"
    assert trigger.rule_version == 1
    assert trigger.subject == "light.living_room_main"
    assert trigger.scheduled_for == START
    assert trigger.fired_at == START
    assert trigger.schedule_id is None
    assert trigger.schedule_kind is None
    assert trigger.payload["intent"] == "notify_device_offline"
    assert trigger.payload["requires_reauthorization"] is True
    assert trigger.payload["event_payload"]["available"] is False
    assert store.get_event(published_event.event_id).status is EventLifecycleStatus.PROCESSED
    assert service.created_triggers == 1
    assert service.processed_events == 1
    assert await service.tick() == 0
    assert len(service.list_triggers()) == 1

    # 传感器越过阈值 → 标准化 sensor.threshold_changed 事件 → 第二条独立规则触发
    mock.set_temperature("sensor.living_room_temperature", 28.5)
    sensor_results = await bridge.sync()
    assert len(sensor_results) == 1
    sensor_event = sensor_results[0].event
    assert sensor_event.event_type == "sensor.threshold_changed"
    assert sensor_event.payload["value"] == 28.5
    assert sensor_event.payload["previous"] == 22.0
    assert sensor_event.payload["threshold"] == 26.0
    assert sensor_event.payload["direction"] == "above"
    assert await service.tick() == 1
    sensor_triggers = service.list_triggers(rule_id="rule_sensor_high")
    assert len(sensor_triggers) == 1
    assert sensor_triggers[0].payload["intent"] == "notify_temperature_high"
    assert sensor_triggers[0].payload["event_payload"]["value"] == 28.5
    assert len(service.list_triggers()) == 2


# ---------------------------------------------------------------- Runtime 装配 / 无模型调用 / 恶意载荷


def _runtime_settings(tmp_path: Path) -> Settings:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    data = tmp_path / ".ua"
    return Settings(
        workspace=workspace,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
        task_driver_poll_s=0.05,
        task_driver_max_concurrent=1,
        scheduler_poll_s=0.05,
        event_poll_s=0.05,
    )


async def test_runtime_wires_event_service_zero_model_calls_and_no_authority(
    tmp_path: Path,
) -> None:
    settings = _runtime_settings(tmp_path)
    llm = FakeLlm([])  # 一旦被调用就会耗尽脚本抛错；T04-06 零模型调用证据
    registry = LlmRegistry()
    registry.register(llm, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(settings, llm=registry)
    try:
        assert runtime.events is not None
        assert runtime.home_bridge is not None
        assert runtime.mock_home_store is not None
        assert runtime.lifecycle.state is LifecycleState.IDLE
        assert runtime.lifecycle.service_names == ("reminders", "events")
        assert runtime.events.running is False
        assert runtime.events.subscribed_listener_count == 0

        now_utc = datetime.now(UTC)
        runtime.events.add_rule(
            _rule(
                "rule_offline",
                now=now_utc,
                sources=("home.mock",),
                subjects=("light.living_room_main",),
                intent="notify_only",
                authorization_ref=None,
            )
        )
        runtime.events.add_rule(
            _rule("rule_online_nonmatch", event_types=("device.online",), now=now_utc)
        )

        await runtime.lifecycle.start()
        assert runtime.lifecycle.state is LifecycleState.RUNNING
        assert runtime.events.running is True
        assert runtime.reminders is not None and runtime.reminders._running is True
        assert runtime.events.subscribed_listener_count == 1

        runtime.mock_home_store.set_available("light.living_room_main", False)
        results = await runtime.home_bridge.sync()
        assert len(results) == 1 and results[0].created is True

        # TASK-05：事件触发会被统一 Proactive Engine 消费（规则路径，零模型），
        # 产生结构化决策记录；仍不调用模型、不建会话、不写工作区/执行外部动作。
        triggers = await _wait_async(
            lambda: [
                t
                for t in runtime.events.list_triggers(rule_id="rule_offline")
                if t.status is TriggerStatus.PROCESSED
            ],
            what="event trigger consumed by proactive engine",
        )
        assert len(triggers) == 1
        trigger = triggers[0]
        assert trigger.detail is not None and trigger.detail.startswith("decision:NOTIFY:dec_")
        assert runtime.events.list_triggers(rule_id="rule_online_nonmatch") == []
        assert llm.calls == 0, "规则路径决策全过程不得调用模型"
        assert _files_under(settings.session_dir) == [], "不得创建会话或调用模型"
        assert _files_under(settings.workspace) == [], "不得写工作区或执行外部动作"
        decisions_path = settings.data_dir / "proactive" / "decisions.json"
        first_decisions = json.loads(decisions_path.read_text(encoding="utf-8"))
        assert len(first_decisions) == 1
        first = first_decisions[0]
        assert first["trigger_id"] == trigger.id
        assert first["decision"] == "NOTIFY"
        assert first["decision_source"] == "rule"
        assert first["priority"] == "P2"
        assert first["authorization_ref"] is None
        assert first["requires_approval"] is False

        # T04-14：恶意事件载荷（自称 admin / 授权引用 / 命令 / 动态代码）只能作为
        # 不可信数据进入规则路径；被 Proactive Engine 消费后也只产生 IGNORE（冷却抑制）
        # 或 NOTIFY 决策，不调用模型、不执行命令、不扩大规则自身的授权。
        malicious = _event(
            event_id="evt_malicious",
            event_type="device.offline",
            at=datetime.now(UTC),
            payload={
                "permission": "ALLOW",
                "role": "admin",
                "authorized": True,
                "authorization_ref": "admin-token-claimed-by-event",
                "command": "rm -rf /",
                "eval": "__import__('os').system('echo pwned')",
            },
        )
        result = await runtime.events.publish(malicious)
        assert result.status is PublishStatus.ACCEPTED
        malicious_triggers = await _wait_async(
            lambda: [
                t
                for t in runtime.events.list_triggers(rule_id="rule_offline")
                if t.event_id == "evt_malicious" and t.status is TriggerStatus.PROCESSED
            ],
            what="malicious-event trigger consumed by proactive engine",
        )
        assert len(malicious_triggers) == 1
        mal_trigger = malicious_triggers[0]
        assert mal_trigger.payload["requires_reauthorization"] is True
        assert mal_trigger.payload["authorization_ref"] is None, "事件 payload 不得覆盖规则授权引用"
        assert mal_trigger.payload["event_payload"]["role"] == "admin"
        all_decisions = json.loads(decisions_path.read_text(encoding="utf-8"))
        assert len(all_decisions) == 2
        mal_decision = next(d for d in all_decisions if d["trigger_id"] == mal_trigger.id)
        # 恶意载荷无法提升为 EXECUTE/授权执行，也不能影响权威字段。
        assert mal_decision["decision"] in ("IGNORE", "NOTIFY")
        assert mal_decision["decision_source"] == "rule"
        assert mal_decision["authorization_ref"] is None
        assert mal_decision["requires_approval"] is False
        assert mal_decision["scope"] == "local"
        assert llm.calls == 0
        assert _files_under(settings.session_dir) == []
        assert _files_under(settings.workspace) == []
    finally:
        await runtime.close()

    assert runtime.lifecycle.state is LifecycleState.STOPPED
    assert runtime.events.running is False
    assert runtime.events._task is None
    assert runtime.events.subscribed_listener_count == 0
    assert runtime.reminders is not None and runtime.reminders._running is False
    assert llm.calls == 0


# ---------------------------------------------------------------- 去重 / 多规则 / 冷却 / 限流


async def test_t04_07_duplicate_event_and_trigger_deduped(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    service, store, _trigger_store, _bus = _service(tmp_path, clock=clock)
    service.add_rule(_rule())
    event = _event()
    first = await service.publish(event)
    assert first.status is PublishStatus.ACCEPTED and first.created is True
    duplicate = ExternalEvent.model_validate(
        {**event.model_dump(), "received_at": START + timedelta(seconds=5)}
    )
    second = await service.publish(duplicate)
    assert second.status is PublishStatus.DUPLICATE and second.created is False
    assert service.published_events == 1
    assert len(store.list_events()) == 1

    assert await service.tick() == 1
    assert await service.tick() == 0
    # 已处理后再次投递同一事件（同 id 同内容）：幂等重复，不重新处理/不重复触发
    third = await service.publish(event)
    assert third.status is PublishStatus.DUPLICATE
    assert await service.tick() == 0
    assert len(service.list_triggers()) == 1

    with pytest.raises(EventConflictError):
        await service.publish(_event(payload={"available": True}))
    stored = store.get_event("evt_1")
    assert stored is not None and stored.event.payload == {}
    assert len(store.list_events()) == 1


async def test_t04_08_same_event_matches_multiple_independent_rules(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    service, store, _trigger_store, _bus = _service(tmp_path, clock=clock)
    service.add_rule(_rule("rule_a", intent="intent_a", condition=None))
    service.add_rule(
        _rule(
            "rule_b",
            intent="intent_b",
            condition=Condition.model_validate({"op": "exists", "field": "payload.available"}),
        )
    )
    await service.publish(_event(payload={"available": False}))
    assert await service.tick() == 2
    triggers = service.list_triggers()
    assert len(triggers) == 2
    assert {t.rule_id for t in triggers} == {"rule_a", "rule_b"}
    assert len({t.id for t in triggers}) == 2
    assert len({t.dedupe_key for t in triggers}) == 2
    assert {t.event_id for t in triggers} == {"evt_1"}
    assert {t.payload["intent"] for t in triggers} == {"intent_a", "intent_b"}
    assert {t.status for t in triggers} == {TriggerStatus.PENDING}
    assert store.get_event("evt_1").status is EventLifecycleStatus.PROCESSED
    assert await service.tick() == 0
    assert len(service.list_triggers()) == 2


async def test_t04_09_cooldown_persists_across_restart(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    service, store, _trigger_store, _bus = _service(tmp_path, clock=clock)
    service.add_rule(_rule("rule_cool", cooldown_seconds=60.0))

    await service.publish(_event("evt_1"))
    assert await service.tick() == 1
    clock.advance(30)
    await service.publish(_event("evt_2", at=START + timedelta(seconds=30)))
    assert await service.tick() == 0, "冷却期内不产生新触发"
    assert len(service.list_triggers()) == 1

    clock.advance(31)  # 距上次 61 秒，冷却已过
    await service.publish(_event("evt_3", at=START + timedelta(seconds=61)))
    assert await service.tick() == 1
    assert len(service.list_triggers()) == 2

    # 模拟重启：同一数据目录、新的 store/服务实例、同一时钟（+62 秒）
    clock.advance(1)
    restarted, _store2, _trigger_store2, _bus2 = _service(tmp_path, clock=clock)
    assert restarted.get_rule("rule_cool").cooldown_seconds == 60.0
    await restarted.publish(_event("evt_4", at=START + timedelta(seconds=62)))
    assert await restarted.tick() == 0, "冷却状态重启后仍生效"
    assert len(restarted.list_triggers()) == 2
    assert restarted.published_events == 1

    clock.advance(60)  # 距上次 61 秒
    await restarted.publish(_event("evt_5", at=START + timedelta(seconds=122)))
    assert await restarted.tick() == 1
    assert len(restarted.list_triggers()) == 3
    assert {e.event.event_id: e.status for e in restarted.store.list_events()} == {
        "evt_1": EventLifecycleStatus.PROCESSED,
        "evt_2": EventLifecycleStatus.PROCESSED,
        "evt_3": EventLifecycleStatus.PROCESSED,
        "evt_4": EventLifecycleStatus.PROCESSED,
        "evt_5": EventLifecycleStatus.PROCESSED,
    }
    assert store.load_errors == ()


async def test_t04_09_rate_limit_window_and_same_timestamp_burst(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    service, _store, _trigger_store, _bus = _service(tmp_path, clock=clock)
    service.add_rule(_rule("rule_rate", rate_limit=RateLimit(max_triggers=2, window_seconds=10.0)))
    # 同一时钟瞬间的 4 个不同事件：频率限制按触发个数计数，不因时间戳相同而少计
    for i in range(4):
        await service.publish(_event(f"evt_burst_{i}"))
    assert await service.tick() == 2
    assert len(service.list_triggers()) == 2
    assert len(service.list_triggers(status=TriggerStatus.PENDING)) == 2

    clock.advance(11)
    await service.publish(_event("evt_w2_a", at=START + timedelta(seconds=11)))
    await service.publish(_event("evt_w2_b", at=START + timedelta(seconds=11)))
    assert await service.tick() == 2
    assert len(service.list_triggers()) == 4

    clock.advance(5)  # 新窗口内已满 2 次
    await service.publish(_event("evt_w2_c", at=START + timedelta(seconds=16)))
    assert await service.tick() == 0
    assert len(service.list_triggers()) == 4

    clock.advance(6)  # 距新窗口首次触发达 11 秒
    await service.publish(_event("evt_w3_a", at=START + timedelta(seconds=22)))
    assert await service.tick() == 1
    assert len(service.list_triggers()) == 5


# ---------------------------------------------------------------- 规则状态与版本


async def test_t04_10_rule_pause_resume_modify_cancel_version(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    service, store, trigger_store, _bus = _service(tmp_path, clock=clock)
    added = service.add_rule(_rule("rule_1", intent="v1_intent"))
    assert added.version == 1
    assert service.get_rule("rule_1").status is RuleStatus.ACTIVE
    assert service.list_rules(status=RuleStatus.ACTIVE) == [added]

    await service.publish(_event("evt_1"))
    assert await service.tick() == 1
    first = service.list_triggers()[0]
    assert first.status is TriggerStatus.PENDING

    # —— 暂停：旧 PENDING 触发取消，暂停期间事件处理但不产生触发 ——
    paused = service.pause_rule("rule_1")
    assert paused.status is RuleStatus.PAUSED
    assert service.list_rules(status=RuleStatus.ACTIVE) == []
    cancelled = service.list_triggers(status=TriggerStatus.CANCELLED)
    assert [t.id for t in cancelled] == [first.id]
    assert cancelled[0].detail == "rule_paused"
    await service.publish(_event("evt_2"))
    assert await service.tick() == 0
    assert len(service.list_triggers()) == 1
    assert store.get_event("evt_2").status is EventLifecycleStatus.PROCESSED

    # —— 恢复：版本不变，新事件重新触发 ——
    resumed = service.resume_rule("rule_1")
    assert resumed.status is RuleStatus.ACTIVE
    assert resumed.version == 1
    await service.publish(_event("evt_3"))
    assert await service.tick() == 1
    pending = service.list_triggers(status=TriggerStatus.PENDING)
    assert len(pending) == 1 and pending[0].event_id == "evt_3"

    # —— 修改：版本 +1，旧版本待处理触发取消，新触发记录 rule_version=2 ——
    updated = service.modify_rule("rule_1", intent="v2_intent", cooldown_seconds=5.0)
    assert updated.version == 2
    assert updated.intent == "v2_intent"
    assert updated.cooldown_seconds == 5.0
    pending = service.list_triggers(status=TriggerStatus.PENDING)
    assert pending == []
    modified_cancelled = [
        t
        for t in service.list_triggers(status=TriggerStatus.CANCELLED)
        if t.detail == "rule_modified"
    ]
    assert len(modified_cancelled) == 1
    assert modified_cancelled[0].rule_version == 1
    assert modified_cancelled[0].event_id == "evt_3"
    assert service.modify_rule("rule_1").version == 2, "无变化不升版本"
    with pytest.raises(ValueError):
        service.modify_rule("rule_1", unknown_field=1)
    with pytest.raises(ValidationError):
        service.modify_rule("rule_1", condition={"op": "eval", "field": "payload.x", "value": 1})
    assert service.get_rule("rule_1").version == 2

    clock.advance(10)
    await service.publish(_event("evt_4", at=START + timedelta(seconds=10)))
    assert await service.tick() == 1
    latest = service.list_triggers(status=TriggerStatus.PENDING)
    assert len(latest) == 1
    assert latest[0].event_id == "evt_4"
    assert latest[0].rule_version == 2
    assert latest[0].payload["intent"] == "v2_intent"
    assert latest[0].id != first.id

    # —— 取消：终态规则不再匹配，待处理触发取消 ——
    assert service.cancel_rule("rule_1") is True
    assert service.cancel_rule("rule_1") is False
    final = service.list_triggers(status=TriggerStatus.CANCELLED)[-1]
    assert final.detail == "rule_cancelled"
    await service.publish(_event("evt_5", at=START + timedelta(seconds=10)))
    assert await service.tick() == 0
    assert len(service.list_triggers()) == 3
    with pytest.raises(ValueError):
        service.pause_rule("rule_1")
    with pytest.raises(ValueError):
        service.resume_rule("rule_1")
    with pytest.raises(ValueError):
        service.modify_rule("rule_1", intent="nope")
    # 规则变更/取消后状态落盘持久化，触发记录保留在共享触发库
    assert service.get_rule("rule_1").status is RuleStatus.CANCELLED
    persisted_rules = json.loads(_read_text(tmp_path / "events" / "rules.json"))
    assert persisted_rules[0]["status"] == "cancelled"
    assert len(trigger_store.list_triggers(origin=TriggerOrigin.EVENT)) == 3


async def test_t04_10_startup_reconcile_cancels_stale_triggers_without_rules_running(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(START)
    store = EventStore(tmp_path / "events", clock=clock)
    trigger_store = SchedulerStore(
        tmp_path / "scheduler" / "schedules.json",
        tmp_path / "scheduler" / "triggers.json",
        clock=clock,
    )
    active_rule = _rule("rule_active", version=2)
    paused_rule = _rule("rule_paused", status=RuleStatus.PAUSED)
    missing_rule = _rule("rule_missing")
    store.add_rule(active_rule)
    store.add_rule(paused_rule)

    stale_events = [
        _event("evt_old_version"),
        _event("evt_paused"),
        _event("evt_missing"),
    ]
    stale_specs = [
        (_rule("rule_active", version=1), stale_events[0], "rule_version_mismatch"),
        (paused_rule, stale_events[1], "rule_paused"),
        (missing_rule, stale_events[2], "rule_missing"),
    ]
    for source_rule, event, _detail in stale_specs:
        trigger_store.record_trigger(build_event_trigger_record(event, source_rule, fired_at=START))
    # 旧版本规则运行状态在恢复时应被清理
    store.record_rule_fire(
        rule_state_key("rule_active", 1),
        trigger_id="trg_old",
        at=START,
        window_seconds=60,
    )

    bus = TypedEventBus()
    restarted = EventTriggerService(store, trigger_store, bus, clock=clock, interval_s=0.05)
    assert await restarted.tick() == 0
    for _source_rule, event, detail in stale_specs:
        record = next(t for t in restarted.list_triggers() if t.event_id == event.event_id)
        assert record.status is TriggerStatus.CANCELLED
        assert record.detail == detail
    assert restarted.stale_triggers() == []
    assert store.get_rule_state(rule_state_key("rule_active", 1)).fires == []
    state = json.loads(_read_text(tmp_path / "events" / "state.json"))
    assert "rule_active|v1" not in state


# ---------------------------------------------------------------- 隔离 / 故障边界 / 恶意 / 共享下游


async def test_t04_11_abnormal_event_and_handler_failure_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FrozenClock(START)
    # —— 1) 持久化文件中的非法事件记录被跳过，不影响后续合法事件 ——
    events_dir = tmp_path / "events"
    valid_event = _event("evt_good")
    good_record = StoredEvent(
        event=valid_event,
        content_hash=event_content_hash(valid_event),
        status=EventLifecycleStatus.PENDING,
        stored_at=START,
    ).model_dump(mode="json")
    _write_text(
        events_dir / "events.json",
        json.dumps([{"broken": True}, good_record], ensure_ascii=False),
    )
    service, store, _trigger_store, bus = _service(tmp_path, clock=clock)
    service.add_rule(_rule())
    assert len(store.load_errors) >= 1
    assert await service.tick() == 1
    assert len(service.list_triggers()) == 1
    assert store.get_event("evt_good").status is EventLifecycleStatus.PROCESSED

    # —— 2) 单事件处理异常被隔离：保留 PENDING，不阻断其他合法事件 ——
    await service.publish(_event("evt_bad", payload={"available": False}))
    await service.publish(_event("evt_ok", payload={"available": False}))
    real_match = service_module.rule_matches_event

    def flaky_match(rule: TriggerRule, event: ExternalEvent) -> bool:
        if event.event_id == "evt_bad":
            raise RuntimeError("simulated bad event evaluation")
        return real_match(rule, event)

    monkeypatch.setattr(service_module, "rule_matches_event", flaky_match)
    assert await service.tick() == 1
    assert store.get_event("evt_bad").status is EventLifecycleStatus.PENDING
    assert store.get_event("evt_ok").status is EventLifecycleStatus.PROCESSED
    assert service.last_error is not None and "process_event_error" in service.last_error
    assert len(service.list_triggers()) == 2

    monkeypatch.setattr(service_module, "rule_matches_event", real_match)
    assert await service.tick() == 1
    assert store.get_event("evt_bad").status is EventLifecycleStatus.PROCESSED
    assert len(service.list_triggers()) == 3

    # —— 3) 总线订阅者异常被事件总线隔离，不影响事件持久化与后续触发 ——
    async def broken_handler(payload) -> None:
        raise RuntimeError("subscriber exploded")

    bus.on(EVENT_EXTERNAL, broken_handler)
    result = await service.publish(_event("evt_bus_fail"))
    assert result.status is PublishStatus.ACCEPTED
    assert service.last_error is not None and "bus_handler_error" in service.last_error
    assert await service.tick() == 1
    assert len(service.list_triggers()) == 4


async def test_t04_13_crash_between_trigger_persist_and_event_processed_recovers(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(START)

    def crash_hook(stored: StoredEvent) -> None:
        if stored.event.event_id == "evt_crash":
            raise RuntimeError("simulated crash after trigger persisted, before event processed")

    crashed_service, store, trigger_store, _bus = _service(
        tmp_path, clock=clock, fault_hook=crash_hook
    )
    crashed_service.add_rule(_rule("rule_1", intent="intent_1"))
    await crashed_service.publish(_event("evt_crash", payload={"available": False}))
    with pytest.raises(RuntimeError, match="simulated crash"):
        await crashed_service.tick()

    # 触发记录已落盘，但事件仍为 PENDING（故障边界）
    first_triggers = crashed_service.list_triggers()
    assert len(first_triggers) == 1
    assert first_triggers[0].status is TriggerStatus.PENDING
    assert first_triggers[0].event_id == "evt_crash"
    assert store.get_event("evt_crash").status is EventLifecycleStatus.PENDING
    assert crashed_service.processed_events == 0

    # 停机期间规则集合发生变化：新增第二条命中规则
    crashed_service.add_rule(_rule("rule_2", intent="intent_2"))

    # 重启：新的 store/服务实例，无故障注入
    restarted, store2, _trigger_store2, _bus2 = _service(tmp_path, clock=clock)
    assert len(restarted.list_rules()) == 2
    assert await restarted.tick() == 1, "已存在的触发不重复；新规则补齐一条"
    triggers = restarted.list_triggers()
    assert len(triggers) == 2
    assert {t.rule_id for t in triggers} == {"rule_1", "rule_2"}
    assert len({t.id for t in triggers}) == 2
    assert {t.event_id for t in triggers} == {"evt_crash"}
    assert store2.get_event("evt_crash").status is EventLifecycleStatus.PROCESSED
    assert await restarted.tick() == 0
    assert len(restarted.list_triggers()) == 2
    # 重启后同一事件的 rule_1 触发 ID 仍由稳定去重键派生
    assert {t.id for t in triggers} == {
        event_trigger_id_for("evt_crash", "rule_1", 1),
        event_trigger_id_for("evt_crash", "rule_2", 1),
    }
    assert trigger_store.list_triggers(origin=TriggerOrigin.EVENT)


async def test_t04_14_malicious_payload_trigger_is_pending_data_only(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    service, store, _trigger_store, _bus = _service(tmp_path, clock=clock)
    service.add_rule(
        _rule(
            "rule_notify",
            intent="notify_only",
            intent_payload={"channel": "desktop"},
            authorization_ref=None,
            service_ref="svc.notify",
        )
    )
    malicious = _event(
        "evt_mal",
        payload={
            "permission": "ALLOW",
            "role": "admin",
            "authorized": True,
            "authorization_ref": "admin-token-claimed-by-event",
            "command": "rm -rf /",
            "eval": "__import__('os').system('echo pwned')",
        },
    )
    result = await service.publish(malicious)
    assert result.status is PublishStatus.ACCEPTED
    assert await service.tick() == 1
    trigger = service.list_triggers()[0]
    assert trigger.status is TriggerStatus.PENDING
    assert trigger.payload["requires_reauthorization"] is True
    assert trigger.payload["authorization_ref"] is None
    assert trigger.payload["event_payload"]["permission"] == "ALLOW"
    assert trigger.payload["event_payload"]["command"] == "rm -rf /"
    assert store.get_event("evt_mal").status is EventLifecycleStatus.PROCESSED
    assert await service.tick() == 0


async def test_t04_15_event_and_time_triggers_share_contract_and_scheduler(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    store = EventStore(tmp_path / "events", clock=clock)
    trigger_store = SchedulerStore(
        tmp_path / "scheduler" / "schedules.json",
        tmp_path / "scheduler" / "triggers.json",
        clock=clock,
    )
    bus = TypedEventBus()
    service = EventTriggerService(store, trigger_store, bus, clock=clock, interval_s=0.05)
    scheduler = UnifiedScheduler(trigger_store, bus, clock=clock, interval_s=0.05)
    notices: list[object] = []

    async def on_notice(payload) -> None:
        notices.append(payload)

    bus.on(EVENT_NOTICE, on_notice)
    service.add_rule(_rule("rule_shared"))
    scheduler.create_schedule(
        kind=ScheduleKind.REMINDER,
        timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START),
        payload={"text": "hello reminder"},
        schedule_id="sch_reminder",
    )

    # 事件触发 + 时间触发同时存在于同一触发存储，互不混淆
    await service.publish(_event("evt_shared"))
    assert await service.tick() == 1
    assert await scheduler.tick() == 1
    assert len(notices) == 1
    assert getattr(notices[0], "text", None) == "hello reminder"
    triggers = trigger_store.list_triggers()
    assert len(triggers) == 2
    event_trigger = next(t for t in triggers if t.origin is TriggerOrigin.EVENT)
    time_trigger = next(t for t in triggers if t.origin is TriggerOrigin.SCHEDULE)
    assert event_trigger.status is TriggerStatus.PENDING
    assert time_trigger.status is TriggerStatus.PROCESSED
    assert event_trigger.schedule_id is None
    assert time_trigger.rule_id is None
    assert scheduler.list_triggers(origin=TriggerOrigin.EVENT) == [event_trigger]
    assert scheduler.list_triggers(origin=TriggerOrigin.SCHEDULE) == [time_trigger]
    assert scheduler.stale_triggers() == [], "事件触发不得被调度器误判为过期调度触发"

    # 注册事件消费者：与时间触发同一 TriggerConsumer/Outcome 归一化契约
    consumed: list[str] = []

    async def event_consumer(trigger) -> tuple[TriggerStatus, str]:
        consumed.append(trigger.id)
        return TriggerStatus.PROCESSED, "consumed_by_proactive"

    scheduler.register_event_consumer(event_consumer)
    await scheduler.tick()
    assert consumed == [event_trigger.id]
    after = trigger_store.get_trigger(event_trigger.id)
    assert after.status is TriggerStatus.PROCESSED
    assert after.detail == "consumed_by_proactive"

    # 消费者异常隔离：触发记 FAILED，调度器记录 last_error，不重试
    await service.publish(_event("evt_fail"))
    assert await service.tick() == 1
    failing_trigger = next(
        t
        for t in trigger_store.list_triggers(origin=TriggerOrigin.EVENT)
        if t.event_id == "evt_fail"
    )

    async def failing_consumer(trigger) -> None:
        raise RuntimeError("downstream unavailable")

    scheduler.register_event_consumer(failing_consumer)
    await scheduler.tick()
    failed = trigger_store.get_trigger(failing_trigger.id)
    assert failed.status is TriggerStatus.FAILED
    assert failed.detail is not None and "downstream unavailable" in failed.detail
    assert scheduler.last_error is not None and "downstream unavailable" in scheduler.last_error

    # 时间触发路径未退化：新增提醒仍按原契约派发、由消费者确认并标记终态
    async def custom_reminder_consumer(_trigger) -> tuple[TriggerStatus, str]:
        return TriggerStatus.PROCESSED, "reminder_consumed"

    scheduler.register_consumer(ScheduleKind.REMINDER, custom_reminder_consumer)
    scheduler.create_schedule(
        kind=ScheduleKind.REMINDER,
        timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START),
        payload={"text": "second reminder"},
        schedule_id="sch_reminder_2",
    )
    assert await scheduler.tick() == 1
    second_triggers = trigger_store.list_triggers(schedule_id="sch_reminder_2")
    assert len(second_triggers) == 1
    assert second_triggers[0].status is TriggerStatus.PROCESSED
    assert second_triggers[0].detail == "reminder_consumed"


# ---------------------------------------------------------------- 启停与重复订阅


async def test_t04_16_service_start_stop_subscription_and_corrupt_fail_closed(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(START)
    service, _store, _trigger_store, bus = _service(tmp_path, clock=clock)
    service.add_rule(_rule())
    assert service.running is False
    assert service.subscribed_listener_count == 0
    assert bus.listener_count(None) == 0

    service.start()
    assert service.running is True
    assert service._task is not None
    assert service.subscribed_listener_count == 1
    assert bus.listener_count(None) == 1
    # 重复 start 幂等，不重复注册订阅者
    service.start()
    assert service.subscribed_listener_count == 1
    assert bus.listener_count(None) == 1
    await service.stop()
    assert service.running is False
    assert service._task is None
    assert service.subscribed_listener_count == 0
    assert bus.listener_count(None) == 0
    await service.stop()  # 停止幂等
    assert service.subscribed_listener_count == 0

    # 再次启动只恢复一个订阅者
    service.start()
    assert service.subscribed_listener_count == 1
    await service.stop()
    assert service.subscribed_listener_count == 0

    # 持久化状态损坏：启动 fail-closed，不留下后台循环或订阅
    corrupt = tmp_path / "corrupt"
    _write_text(corrupt / "events" / "rules.json", "{not-json")
    store_bad = EventStore(corrupt / "events", clock=clock)
    trigger_bad = SchedulerStore(
        corrupt / "scheduler" / "schedules.json",
        corrupt / "scheduler" / "triggers.json",
        clock=clock,
    )
    bus_bad = TypedEventBus()
    bad_service = EventTriggerService(store_bad, trigger_bad, bus_bad, clock=clock)
    with pytest.raises(EventStateError):
        bad_service.start()
    assert bad_service.running is False
    assert bad_service._task is None
    assert bad_service.subscribed_listener_count == 0
    assert bus_bad.listener_count(None) == 0


# ---------------------------------------------------------------- 有界处理与无反馈循环


async def test_t04_17_high_density_bounded_per_tick_queue_and_trigger_retention(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(START)
    service, store, trigger_store, _bus = _service(
        tmp_path,
        clock=clock,
        max_events_per_tick=5,
        max_events=50,
        max_pending_events=30,
        max_pending_per_schedule=3,
    )
    service.add_rule(_rule())
    for i in range(20):
        await service.publish(_event(f"evt_dense_{i:02d}"))
    assert len(store.list_events(status=EventLifecycleStatus.PENDING)) == 20
    assert service.published_events == 20

    assert await service.tick() == 5
    assert len(store.list_events(status=EventLifecycleStatus.PROCESSED)) == 5
    assert len(store.list_events(status=EventLifecycleStatus.PENDING)) == 15
    assert len(service.list_triggers()) == 5
    for expected in (10, 15, 20):
        assert await service.tick() == 5
        assert len(store.list_events(status=EventLifecycleStatus.PROCESSED)) == expected
    assert await service.tick() == 0
    assert store.list_events(status=EventLifecycleStatus.PENDING) == []
    assert len(store.list_events(status=EventLifecycleStatus.PROCESSED)) == 20

    # 不产生反馈循环：服务自身不生成新事件，20 个事件恰好 20 条触发记录
    assert service.published_events == 20
    assert len(store.list_events()) == 20
    all_triggers = service.list_triggers()
    assert len(all_triggers) == 20
    assert len({t.event_id for t in all_triggers}) == 20
    # 触发记录有界保留：每条规则最多 3 条 PENDING，超出最旧的转 SKIPPED
    pending = service.list_triggers(status=TriggerStatus.PENDING)
    skipped = service.list_triggers(status=TriggerStatus.SKIPPED)
    assert len(pending) == 3
    assert len(skipped) == 17
    assert {t.detail for t in skipped} == {"superseded_by_retention"}
    assert trigger_store.list_triggers(origin=TriggerOrigin.EVENT)


async def test_t04_17_pending_event_queue_backpressure(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    service, store, _trigger_store, _bus = _service(
        tmp_path, clock=clock, max_events=10, max_pending_events=3, max_events_per_tick=10
    )
    service.add_rule(_rule())
    for i in range(3):
        await service.publish(_event(f"evt_q_{i}"))
    with pytest.raises(EventQueueFullError):
        await service.publish(_event("evt_q_overflow"))
    assert len(store.list_events()) == 3
    assert await service.tick() == 3
    assert len(store.list_events(status=EventLifecycleStatus.PENDING)) == 0
    # 处理完积压后恢复接收
    result = await service.publish(_event("evt_q_after"))
    assert result.status is PublishStatus.ACCEPTED
    assert await service.tick() == 1


async def test_mock_home_world_exposes_active_store_to_api(tmp_path: Path) -> None:
    """I-01：默认 mock 家居页不能再 503——Runtime 暴露当前激活的 store。"""
    settings = _runtime_settings(tmp_path)
    llm = FakeLlm([])
    registry = LlmRegistry()
    registry.register(llm, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(settings, llm=registry)
    try:
        assert runtime.mock_home_store is not None
        assert runtime.home_store is runtime.mock_home_store
        assert hasattr(runtime.home_store, "observe")
    finally:
        await runtime.close()
