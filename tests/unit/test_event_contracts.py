"""TASK-04 单元测试：外部事件契约、条件求值、规则模型与事件持久化。

覆盖验收项：T04-01（合法事件接入契约）、T04-02（非法事件/超限载荷拒绝）、
T04-03（类型/来源/对象/作用域匹配）、T04-04（结构化条件匹配）、T04-05（不匹配不触发）、
T04-14（恶意载荷不产生越权契约）以及 TASK-03 共享触发契约的 event 扩展。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from universal_agent.platform.events.contracts import (
    MAX_CONDITION_DEPTH,
    MAX_EVENT_PAYLOAD_BYTES,
    MAX_EVENT_PAYLOAD_DEPTH,
    MAX_EVENT_PAYLOAD_KEYS,
    Condition,
    ExternalEvent,
    RuleStatus,
    TriggerRule,
    build_event_trigger_record,
    evaluate_condition,
    event_content_hash,
    new_event_id,
    rule_matches_event,
)
from universal_agent.platform.events.store import (
    EventConflictError,
    EventLifecycleStatus,
    EventQueueFullError,
    EventStateError,
    EventStore,
    StoredEvent,
    rule_state_key,
)
from universal_agent.platform.infrastructure.scheduler.contracts import (
    TriggerOrigin,
    TriggerReason,
    TriggerRecord,
    TriggerStatus,
    event_dedupe_key_for,
    event_trigger_id_for,
)

START = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)


def _event(**overrides) -> ExternalEvent:
    data = {
        "event_id": "evt_1",
        "event_type": "device.offline",
        "source": "home.mock",
        "subject": "light.living_room_main",
        "occurred_at": START,
        "received_at": START,
        "scope": "local",
        "payload": {"available": False, "entity_id": "light.living_room_main"},
    }
    data.update(overrides)
    return ExternalEvent(**data)


def _rule(rule_id: str = "rule_1", event_types=("device.offline",), **overrides) -> TriggerRule:
    data = {
        "id": rule_id,
        "event_types": tuple(event_types),
        "intent": "notify_device_offline",
        "created_at": START,
        "updated_at": START,
    }
    data.update(overrides)
    return TriggerRule(**data)


# ---------------------------------------------------------------- T04-01 / 02


def test_t04_01_valid_external_event_normalizes_time_and_keeps_fields() -> None:
    local_tz = timezone(timedelta(hours=8))
    occurred = datetime(2026, 12, 16, 16, 30, tzinfo=local_tz)
    received = datetime(2026, 12, 16, 16, 30, 2, tzinfo=local_tz)
    event = _event(
        occurred_at=occurred,
        received_at=received,
        correlation_id="corr-1",
        payload={"entity_id": "light.living_room_main", "available": False},
    )
    assert event.event_id == "evt_1"
    assert event.event_type == "device.offline"
    assert event.source == "home.mock"
    assert event.subject == "light.living_room_main"
    assert event.occurred_at == datetime(2026, 12, 16, 8, 30, tzinfo=UTC)
    assert event.occurred_at.tzinfo is UTC
    assert event.received_at == datetime(2026, 12, 16, 8, 30, 2, tzinfo=UTC)
    assert event.scope == "local"
    assert event.correlation_id == "corr-1"
    assert event.payload["available"] is False

    minimal = ExternalEvent(
        event_id=new_event_id(),
        event_type="file.changed",
        source="fs.watcher",
        occurred_at=START,
        received_at=START,
    )
    assert minimal.subject is None
    assert minimal.payload == {}
    assert minimal.scope == "local"


def test_t04_01_source_string_is_not_authorization_or_identity() -> None:
    event = _event(payload={"permission": "ALLOW", "role": "admin", "authorized": True})
    # 事件没有权限/身份字段；payload 里的权限声明只是普通数据。
    assert not hasattr(event, "permissions")
    assert not hasattr(event, "role")
    assert event.source == "home.mock"
    with pytest.raises(ValidationError):
        _event(permissions=["admin"])  # 未知顶层字段直接拒绝
    with pytest.raises(ValidationError):
        ExternalEvent.model_validate(
            {
                "event_id": "evt_2",
                "event_type": "device.offline",
                "source": "home.mock",
                "occurred_at": START.isoformat(),
                "received_at": START.isoformat(),
                "role": "admin",
            }
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"event_id": ""},
        {"event_id": "has space"},
        {"event_id": "x" * 129},
        {"event_type": "bad/type"},
        {"event_type": ""},
        {"source": ""},
        {"source": "source with space"},
        {"subject": ""},
        {"subject": "   "},
        {"scope": ""},
        {"scope": "bad scope"},
        {"correlation_id": "   "},
        {"occurred_at": datetime(2026, 12, 16, 8, 0)},  # naive 时间拒绝
        {"received_at": datetime(2026, 12, 16, 8, 0)},
    ],
)
def test_t04_02_invalid_events_are_rejected(overrides: dict) -> None:
    with pytest.raises(ValidationError):
        _event(**overrides)


def test_t04_02_payload_bounds_reject_oversized_deep_and_wide_payloads() -> None:
    # 超过字节上限
    huge = {"blob": "x" * MAX_EVENT_PAYLOAD_BYTES}
    with pytest.raises(ValidationError):
        _event(payload=huge)
    # 超过嵌套深度
    deep: dict = {"leaf": 1}
    for _ in range(MAX_EVENT_PAYLOAD_DEPTH + 1):
        deep = {"next": deep}
    with pytest.raises(ValidationError):
        _event(payload=deep)
    # 超过顶层键数
    wide = {f"k{i}": i for i in range(MAX_EVENT_PAYLOAD_KEYS + 1)}
    with pytest.raises(ValidationError):
        _event(payload=wide)
    # 非 JSON 值 / 非有限浮点
    with pytest.raises(ValidationError):
        _event(payload={"value": object()})
    with pytest.raises(ValidationError):
        _event(payload={"value": float("nan")})
    with pytest.raises(ValidationError):
        _event(payload=["not", "a", "dict"])  # type: ignore[arg-type]


# ---------------------------------------------------------------- T04-03 / 04 / 05


def test_t04_03_type_source_subject_scope_matching() -> None:
    event = _event()
    base = _rule()
    assert rule_matches_event(base, event) is True
    assert rule_matches_event(_rule(event_types=("device.online",)), event) is False
    assert rule_matches_event(_rule(sources=("mqtt.bridge",)), event) is False
    assert rule_matches_event(_rule(sources=("home.mock",)), event) is True
    assert rule_matches_event(_rule(subjects=("light.bedroom_main",)), event) is False
    assert rule_matches_event(_rule(subjects=("light.living_room_main",)), event) is True
    # 未限定对象时任何对象都匹配；限定对象时缺失 subject 不匹配（保守）
    no_subject = _event(subject=None)
    assert rule_matches_event(_rule(), no_subject) is True
    assert rule_matches_event(_rule(subjects=("light.living_room_main",)), no_subject) is False
    # 作用域必须完全相等（防跨作用域越权触发）
    assert rule_matches_event(_rule(scope="other"), event) is False
    assert rule_matches_event(_rule(scope="local"), event) is True
    scoped_event = _event(scope="workspace-a")
    assert rule_matches_event(_rule(scope="local"), scoped_event) is False
    assert rule_matches_event(_rule(scope="workspace-a"), scoped_event) is True


def test_t04_04_structured_condition_evaluation_is_deterministic_and_three_valued() -> None:
    event = _event(
        payload={
            "available": False,
            "level": 22.0,
            "count": 3,
            "name": "living",
            "nested": {"value": 10},
            "flag": True,
            "nothing": None,
        }
    )

    def cond(**data) -> bool:
        return evaluate_condition(Condition.model_validate(data), event)

    # eq / ne：类型类别一致才比较
    assert cond(op="eq", field="payload.name", value="living") is True
    assert cond(op="eq", field="payload.name", value="bedroom") is False
    assert cond(op="ne", field="payload.name", value="bedroom") is True
    assert cond(op="eq", field="payload.available", value=False) is True
    assert cond(op="eq", field="payload.nothing", value=None) is True
    assert cond(op="eq", field="payload.flag", value=True) is True
    assert cond(op="eq", field="payload.count", value=3) is True
    assert cond(op="eq", field="payload.count", value=True) is False  # bool 与 number 不同类
    assert cond(op="eq", field="payload.flag", value=1) is False
    assert cond(op="eq", field="payload.count", value="3") is False  # 类型不匹配 → 不匹配
    # 数值比较
    assert cond(op="gt", field="payload.level", value=20) is True
    assert cond(op="gte", field="payload.level", value=22.0) is True
    assert cond(op="lt", field="payload.level", value=22.0) is False
    assert cond(op="lte", field="payload.count", value=3) is True
    assert cond(op="gt", field="payload.name", value=1) is False  # 非数值 → 不匹配
    assert cond(op="gt", field="payload.flag", value=0) is False
    # exists：顶部字段与嵌套字段
    assert cond(op="exists", field="payload.nested.value") is True
    assert cond(op="exists", field="payload.missing") is False
    assert cond(op="exists", field="payload.nested.missing") is False
    assert cond(op="exists", field="subject") is True
    assert cond(op="exists", field="event_type") is True
    # 多条件组合
    assert (
        cond(
            op="all",
            conditions=[
                {"op": "eq", "field": "event_type", "value": "device.offline"},
                {"op": "gt", "field": "payload.level", "value": 20},
                {"op": "exists", "field": "payload.nested.value"},
            ],
        )
        is True
    )
    assert (
        cond(
            op="all",
            conditions=[
                {"op": "eq", "field": "event_type", "value": "device.offline"},
                {"op": "gt", "field": "payload.level", "value": 100},
            ],
        )
        is False
    )
    assert (
        cond(
            op="any",
            conditions=[
                {"op": "eq", "field": "source", "value": "other"},
                {"op": "eq", "field": "source", "value": "home.mock"},
            ],
        )
        is True
    )
    assert (
        cond(
            op="any",
            conditions=[
                {"op": "eq", "field": "source", "value": "other"},
                {"op": "gt", "field": "payload.level", "value": 100},
            ],
        )
        is False
    )
    # 否定与三值保守行为：缺失字段使内部为 Unknown，否定仍为 Unknown → 不触发
    assert cond(op="not", condition={"op": "eq", "field": "source", "value": "other"}) is True
    assert cond(op="not", condition={"op": "eq", "field": "payload.missing", "value": 1}) is False
    assert cond(op="not", condition={"op": "exists", "field": "payload.missing"}) is True
    assert (
        cond(
            op="any",
            conditions=[
                {"op": "eq", "field": "payload.missing", "value": 1},
                {"op": "eq", "field": "source", "value": "home.mock"},
            ],
        )
        is True
    )
    assert (
        cond(
            op="all",
            conditions=[
                {"op": "eq", "field": "payload.missing", "value": 1},
                {"op": "eq", "field": "source", "value": "home.mock"},
            ],
        )
        is False
    )
    # condition=None 表示无条件匹配
    assert evaluate_condition(None, event) is True


def test_t04_04_malformed_conditions_rejected_no_dynamic_code() -> None:
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "eq", "field": "payload.x"})  # 缺少 value
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "gt", "field": "payload.x", "value": "big"})
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "gt", "field": "payload.x", "value": True})
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "gt", "field": "payload.x", "value": float("inf")})
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "eq", "field": "payload.x"})  # 无值
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "eq", "field": "payload.x", "value": [1, 2]})
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "eq", "field": "payload", "value": 1})
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "eq", "field": "payload.a-b", "value": 1})
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "eq", "field": "__import__('os').system", "value": 1})
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "eval", "field": "payload.x", "value": 1})
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "all", "conditions": []})
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "all", "field": "payload.x", "conditions": []})
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "not", "field": "payload.x"})
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "exists", "field": "payload.x", "value": 1})
    with pytest.raises(ValidationError):
        Condition.model_validate({"op": "eq", "field": "payload.x", "value": 1, "extra": 2})
    with pytest.raises(ValidationError):
        Condition.model_validate(
            {"op": "all", "conditions": [{"op": "exists", "field": "payload.x"}] * 33}
        )
    # 超过深度上限
    node: dict = {"op": "exists", "field": "payload.x"}
    for _ in range(MAX_CONDITION_DEPTH + 1):
        node = {"op": "not", "condition": node}
    with pytest.raises(ValidationError):
        Condition.model_validate(node)
    # 恶意字符串只是普通比较值，不会被当作代码执行
    malicious = Condition.model_validate(
        {"op": "eq", "field": "payload.name", "value": "__import__('os').system('echo pwn')"}
    )
    assert evaluate_condition(malicious, _event(payload={"name": "living"})) is False


def test_t04_05_unmatched_event_does_not_match() -> None:
    event = _event(event_type="sensor.threshold_changed")
    rule = _rule(
        condition=Condition.model_validate({"op": "gt", "field": "payload.level", "value": 10})
    )
    assert rule_matches_event(rule, event) is False


# ---------------------------------------------------------------- 规则模型


def test_rule_model_normalizes_fields_and_validates_limits() -> None:
    rule = _rule(
        event_types=("device.offline", "device.offline", "device.online"),
        sources=("home.mock", "home.mock"),
        subjects=("light.living_room_main",),
    )
    assert rule.event_types == ("device.offline", "device.online")
    assert rule.sources == ("home.mock",)
    assert rule.subjects == ("light.living_room_main",)
    assert rule.status is RuleStatus.ACTIVE
    assert rule.version == 1
    assert rule.cooldown_seconds == 0.0
    assert rule.rate_limit is None
    assert rule.intent == "notify_device_offline"
    with pytest.raises(ValidationError):
        _rule(event_types=())
    with pytest.raises(ValidationError):
        _rule(event_types=("bad type",))
    with pytest.raises(ValidationError):
        _rule(sources=())
    with pytest.raises(ValidationError):
        _rule(subjects=("",))
    with pytest.raises(ValidationError):
        _rule(intent="")
    with pytest.raises(ValidationError):
        _rule(cooldown_seconds=-1)
    with pytest.raises(ValidationError):
        _rule(cooldown_seconds=float("nan"))
    with pytest.raises(ValidationError):
        _rule(rate_limit={"max_triggers": 0, "window_seconds": 10})
    with pytest.raises(ValidationError):
        _rule(rate_limit={"max_triggers": 1, "window_seconds": float("inf")})
    with pytest.raises(ValidationError):
        _rule(version=0)
    with pytest.raises(ValidationError):
        _rule(intent_payload={"blob": "x" * 2048})


def test_condition_and_rule_json_round_trip_is_stable() -> None:
    """持久化写盘再加载必须稳定：dump 含默认字段，validate 按语义而非字段出现与否校验。"""
    condition = Condition.model_validate(
        {
            "op": "any",
            "conditions": [
                {
                    "op": "all",
                    "conditions": [
                        {"op": "eq", "field": "payload.available", "value": False},
                        {"op": "exists", "field": "payload.entity_id"},
                        {
                            "op": "not",
                            "condition": {"op": "gt", "field": "payload.value", "value": 3},
                        },
                    ],
                },
                {"op": "eq", "field": "payload.label", "value": None},
            ],
        }
    )
    rule = _rule(condition=condition, cooldown_seconds=5.0, version=2)
    for reloaded in (
        Condition.model_validate(condition.model_dump(mode="json")),
        Condition.model_validate(json.loads(condition.model_dump_json())),
    ):
        assert reloaded == condition
    restored = TriggerRule.model_validate(rule.model_dump(mode="json"))
    assert restored == rule
    again = TriggerRule.model_validate(json.loads(restored.model_dump_json()))
    assert again == rule
    # 非法形状（显式传入非默认的无关字段）仍被拒绝。
    with pytest.raises(ValidationError):
        Condition.model_validate(
            {"op": "all", "conditions": [{"op": "exists", "field": "payload.x"}], "value": 1}
        )
    with pytest.raises(ValidationError):
        Condition.model_validate(
            {
                "op": "exists",
                "field": "payload.x",
                "conditions": [{"op": "exists", "field": "payload.y"}],
            }
        )


def test_build_event_trigger_record_shares_task03_contract_without_schedule() -> None:
    event = _event(correlation_id="corr-9")
    rule = _rule(
        intent="notify_device_offline",
        intent_payload={"channel": "desktop"},
        service_ref="svc.notify",
        authorization_ref="auth.user_1",
    )
    record = build_event_trigger_record(event, rule, fired_at=START + timedelta(seconds=1))
    assert record.origin is TriggerOrigin.EVENT
    assert record.trigger_reason is TriggerReason.EVENT_MATCH
    assert record.status is TriggerStatus.PENDING
    assert record.id == event_trigger_id_for("evt_1", "rule_1", 1)
    assert record.dedupe_key == event_dedupe_key_for("evt_1", "rule_1", 1)
    assert record.event_id == "evt_1"
    assert record.event_type == "device.offline"
    assert record.rule_id == "rule_1"
    assert record.rule_version == 1
    assert record.subject == "light.living_room_main"
    assert record.schedule_id is None
    assert record.schedule_version is None
    assert record.schedule_kind is None
    assert record.scheduled_for == START
    assert record.fired_at == START + timedelta(seconds=1)
    assert record.scope == "local"
    assert record.correlation_id == "corr-9"
    assert record.payload["intent"] == "notify_device_offline"
    assert record.payload["intent_payload"] == {"channel": "desktop"}
    assert record.payload["event_payload"] == event.payload
    assert record.payload["service_ref"] == "svc.notify"
    assert record.payload["authorization_ref"] == "auth.user_1"
    assert record.payload["requires_reauthorization"] is True

    # 同一事件匹配多条独立规则 → 不同去重键与触发 ID
    other_rule = _rule(rule_id="rule_2", intent="other_intent")
    other = build_event_trigger_record(event, other_rule, fired_at=START)
    assert other.id != record.id
    assert other.dedupe_key != record.dedupe_key
    # 同一规则不同版本也互不覆盖
    v2 = _rule(rule_id="rule_1", version=2)
    upgraded = build_event_trigger_record(event, v2, fired_at=START)
    assert upgraded.dedupe_key != record.dedupe_key
    assert upgraded.id != record.id


def test_trigger_record_origin_fields_are_mutually_exclusive() -> None:
    event = _event()
    rule = _rule()
    base = build_event_trigger_record(event, rule, fired_at=START).model_dump()
    with pytest.raises(ValidationError):
        TriggerRecord.model_validate({**base, "schedule_id": "sch_1"})
    with pytest.raises(ValidationError):
        TriggerRecord.model_validate({**base, "trigger_reason": "scheduled"})
    with pytest.raises(ValidationError):
        TriggerRecord.model_validate({**base, "rule_id": None})
    schedule_base = {
        "id": "trg_x",
        "dedupe_key": "key",
        "origin": "schedule",
        "schedule_id": "sch_1",
        "schedule_version": 1,
        "schedule_kind": "task",
        "trigger_reason": "scheduled",
        "scheduled_for": START,
        "fired_at": START,
    }
    TriggerRecord.model_validate(schedule_base)
    with pytest.raises(ValidationError):
        TriggerRecord.model_validate({**schedule_base, "event_id": "evt_1"})
    with pytest.raises(ValidationError):
        TriggerRecord.model_validate({**schedule_base, "trigger_reason": "event_match"})


# ---------------------------------------------------------------- 事件存储


def test_event_content_hash_ignores_received_at_but_covers_content() -> None:
    event = _event()
    same = _event(received_at=START + timedelta(seconds=5))
    assert event_content_hash(event) == event_content_hash(same)
    different_payload = _event(payload={"available": True})
    assert event_content_hash(event) != event_content_hash(different_payload)
    different_subject = _event(subject="light.bedroom_main")
    assert event_content_hash(event) != event_content_hash(different_subject)


def test_event_store_persists_and_reloads_rules_events_state(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "events")
    rule = _rule()
    store.add_rule(rule)
    assert store.get_rule("rule_1") == rule
    with pytest.raises(ValueError):
        store.add_rule(rule)
    with pytest.raises(KeyError):
        store.put_rule(_rule(rule_id="missing"))
    paused = store.pause_rule("rule_1", now=START + timedelta(seconds=1))
    assert paused.status is RuleStatus.PAUSED
    resumed = store.resume_rule("rule_1", now=START + timedelta(seconds=2))
    assert resumed.status is RuleStatus.ACTIVE
    assert store.get_rule("rule_1").version == 1
    assert store.cancel_rule("rule_1", now=START + timedelta(seconds=3)) is True
    assert store.cancel_rule("rule_1", now=START + timedelta(seconds=4)) is False
    with pytest.raises(ValueError):
        store.pause_rule("rule_1", now=START)
    with pytest.raises(ValueError):
        store.resume_rule("rule_1", now=START)

    event = _event()
    stored, created = store.publish(event, now=START)
    assert created is True
    assert stored.status is EventLifecycleStatus.PENDING
    processed = store.mark_event_processed("evt_1", now=START + timedelta(seconds=1))
    assert processed.status is EventLifecycleStatus.PROCESSED
    assert processed.processed_at == START + timedelta(seconds=1)

    key = rule_state_key("rule_1", 1)
    s1 = store.record_rule_fire(key, trigger_id="trg_a", at=START, window_seconds=60)
    assert len(s1.fires) == 1
    # 同一 trigger_id 幂等
    s2 = store.record_rule_fire(key, trigger_id="trg_a", at=START, window_seconds=60)
    assert len(s2.fires) == 1
    # 同一时刻的不同触发各自计数（不受时间分辨率影响）
    s3 = store.record_rule_fire(key, trigger_id="trg_b", at=START, window_seconds=60)
    assert len(s3.fires) == 2
    assert s3.last_triggered_at == START
    # 窗口外的旧触发被修剪
    s4 = store.record_rule_fire(
        key, trigger_id="trg_c", at=START + timedelta(seconds=61), window_seconds=60
    )
    assert [f.trigger_id for f in s4.fires] == ["trg_c"]

    # 新实例从磁盘恢复
    reloaded = EventStore(tmp_path / "events")
    reloaded.load()
    assert reloaded.get_rule("rule_1").status is RuleStatus.CANCELLED
    assert reloaded.get_event("evt_1").status is EventLifecycleStatus.PROCESSED
    restored_state = reloaded.get_rule_state(key)
    assert [f.trigger_id for f in restored_state.fires] == ["trg_c"]
    assert restored_state.last_triggered_at == START + timedelta(seconds=61)
    assert reloaded.load_errors == ()


def test_event_store_conflict_duplicate_and_queue_backpressure(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "events", max_events=10, max_pending_events=2)
    event = _event()
    stored, created = store.publish(event, now=START)
    assert created is True
    stored_again, created_again = store.publish(
        _event(received_at=START + timedelta(seconds=9)), now=START + timedelta(seconds=9)
    )
    assert created_again is False
    assert stored_again.stored_at == stored.stored_at == START
    assert stored_again.event.received_at == START

    conflicting = _event(payload={"available": True})
    with pytest.raises(EventConflictError):
        store.publish(conflicting, now=START + timedelta(seconds=2))
    # 已接收事实不被静默覆盖
    assert store.get_event("evt_1").event.payload["available"] is False

    store.publish(_event(event_id="evt_2"), now=START + timedelta(seconds=1))
    with pytest.raises(EventQueueFullError):
        store.publish(_event(event_id="evt_3"), now=START + timedelta(seconds=2))
    store.mark_event_processed("evt_1", now=START + timedelta(seconds=2))
    stored3, created3 = store.publish(_event(event_id="evt_3"), now=START + timedelta(seconds=3))
    assert created3 is True
    assert stored3.status is EventLifecycleStatus.PENDING


def test_event_store_retention_keeps_pending_and_evicts_oldest_processed(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "events", max_events=3, max_pending_events=2)
    for i in range(1, 5):
        event = _event(event_id=f"evt_{i}")
        store.publish(event, now=START + timedelta(seconds=i))
        if i <= 2:
            store.mark_event_processed(f"evt_{i}", now=START + timedelta(seconds=i))
    # 总数超过 max_events=3 → 淘汰最旧的已处理事件；PENDING 永不淘汰
    ids = {stored.event.event_id for stored in store.list_events()}
    assert "evt_1" not in ids
    assert {"evt_2", "evt_3", "evt_4"} == ids
    assert {s.event.event_id for s in store.list_events(status=EventLifecycleStatus.PENDING)} == {
        "evt_3",
        "evt_4",
    }
    with pytest.raises(EventQueueFullError):
        store.publish(_event(event_id="evt_5"), now=START + timedelta(seconds=5))


def test_event_store_corrupt_state_fails_closed_and_skips_invalid_records(tmp_path: Path) -> None:
    base = tmp_path / "events"
    base.mkdir(parents=True)
    (base / "rules.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(EventStateError):
        EventStore(base).load()
    (base / "rules.json").write_text('{"not": "an array"}', encoding="utf-8")
    with pytest.raises(EventStateError):
        EventStore(base).load()

    # 合法规则 + 非法规则 + 重复 id：非法/重复被跳过且记录 load_errors，不进入可执行集合
    valid_rule = _rule().model_dump(mode="json")
    invalid_rule = {"id": "bad_rule", "event_types": ["device.offline"]}
    (base / "rules.json").write_text(
        json.dumps([valid_rule, invalid_rule, valid_rule], ensure_ascii=False),
        encoding="utf-8",
    )
    store = EventStore(base)
    store.load()
    assert {r.id for r in store.list_rules()} == {"rule_1"}
    assert len(store.load_errors) == 2

    # 事件哈希不匹配 / 非法记录被跳过，合法事件保留
    event = _event()
    good = StoredEvent(
        event=event,
        content_hash=event_content_hash(event),
        status=EventLifecycleStatus.PENDING,
        stored_at=START,
    ).model_dump(mode="json")
    tampered = {**good, "content_hash": "deadbeef"}
    bad_event = {**good, "event_id": "ignored"}  # 未知字段（event 内的 schema 非法）
    (base / "events.json").write_text(
        json.dumps([tampered, bad_event, good], ensure_ascii=False),
        encoding="utf-8",
    )
    store2 = EventStore(base)
    store2.load()
    assert [s.event.event_id for s in store2.list_events()] == ["evt_1"]
    assert store2.get_event("evt_1").status is EventLifecycleStatus.PENDING

    # 状态文件顶层不是对象 → fail-closed；单条坏状态跳过
    (base / "state.json").write_text("[]", encoding="utf-8")
    with pytest.raises(EventStateError):
        EventStore(base).load()
    (base / "state.json").write_text(
        json.dumps(
            {
                "rule_1|v1": {"last_triggered_at": "not-a-time"},
                "ok|v1": {"last_triggered_at": START.isoformat(), "fires": []},
            }
        ),
        encoding="utf-8",
    )
    store3 = EventStore(base)
    store3.load()
    assert store3.get_rule_state("rule_1|v1").fires == []
    assert store3.get_rule_state("ok|v1").last_triggered_at == START
    assert len(store3.load_errors) == 2 + 2 + 1
