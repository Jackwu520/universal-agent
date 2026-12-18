"""TASK-09：主动认知决策到统一通知的真实调用链（确定性规则路径，零模型调用）。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.runtime.proactive.contracts import ProactiveConfig
from universal_agent.agent.runtime.proactive.service import ProactiveEngine
from universal_agent.agent.runtime.proactive.store import ProactiveStore
from universal_agent.platform.bootstrap.notification_wiring import (
    build_notification_service,
    emit_proactive_notice,
)
from universal_agent.platform.infrastructure.notifications.contracts import (
    NoticePriority,
    NoticeType,
)
from universal_agent.platform.infrastructure.scheduler.contracts import (
    ScheduleDefinition,
    ScheduleKind,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleType,
    TriggerOrigin,
    TriggerReason,
    TriggerRecord,
    TriggerStatus,
)
from universal_agent.platform.infrastructure.scheduler.store import SchedulerStore
from universal_agent.security.policy.proactive import ProactiveAuthorizer

START = datetime(2026, 12, 18, 8, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_proactive_decision_reaches_unified_notification(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    scheduler_store = SchedulerStore(
        tmp_path / "scheduler" / "schedules.json",
        tmp_path / "scheduler" / "triggers.json",
        clock=clock,
    )
    schedule = ScheduleDefinition(
        id="sch_proactive",
        kind=ScheduleKind.TASK,
        scope="local",
        timezone="UTC",
        timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START),
        status=ScheduleStatus.ACTIVE,
        payload={},
        version=1,
        created_at=START,
        updated_at=START,
    )
    scheduler_store.add_schedule(schedule)
    trigger = TriggerRecord(
        id="trig_proactive",
        dedupe_key="trig_proactive|sch_proactive|v1",
        origin=TriggerOrigin.SCHEDULE,
        schedule_id=schedule.id,
        schedule_version=schedule.version,
        schedule_kind=schedule.kind,
        trigger_reason=TriggerReason.SCHEDULED,
        scheduled_for=START,
        fired_at=START,
        status=TriggerStatus.PENDING,
        scope="local",
        payload={"intent": "notify", "suggestion": "请检查门锁电量"},
    )
    scheduler_store.record_trigger(trigger)

    notifier = build_notification_service(tmp_path, TypedEventBus(), clock=clock)

    async def on_decision(record: Any) -> None:
        if getattr(record.decision, "value", "") == "IGNORE":
            return
        await emit_proactive_notice(
            notifier,
            decision_id=record.decision_id,
            decision=getattr(record.decision, "value", ""),
            priority=NoticePriority[getattr(record.priority, "name", "P3")],
            type_=NoticeType.PROACTIVE_SUGGESTION,
            title="主动建议",
            body=record.suggestion or record.reason,
            cooldown_key=record.cooldown_key,
        )

    engine = ProactiveEngine(
        config=ProactiveConfig(),
        clock=clock,
        store=ProactiveStore(tmp_path / "proactive"),
        trigger_store=scheduler_store,
        authorizer=ProactiveAuthorizer(),
        model=None,  # 规则路径必须零模型调用
        schedule_lookup=scheduler_store.get_schedule,
        on_decision=on_decision,
    )
    outcome = await engine.consume(trigger)
    assert outcome[0] is TriggerStatus.PROCESSED

    notes = notifier.list_notifications()
    assert len(notes) == 1
    note = notes[0]
    assert note.source.value == "proactive"
    assert note.type is NoticeType.PROACTIVE_SUGGESTION
    assert "门锁电量" in note.body
    assert note.attention.get("counted_by_producer") is True
