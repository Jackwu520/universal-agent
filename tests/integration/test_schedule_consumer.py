"""P2-1：Runtime 装配的 SCHEDULE 消费者与计时器到点唤醒。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.kernel.clock import FrozenClock
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.scheduler.contracts import (
    ScheduleKind,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleType,
    TriggerStatus,
)
from universal_agent.security.permission import PermissionMode

START = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)


async def _runtime(tmp_path: Path, clock: FrozenClock) -> Runtime:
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
    return await Runtime.create(settings, llm=registry, clock=clock)


async def test_schedule_trigger_queues_prompt_and_honors_max_runs(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    runtime = await _runtime(tmp_path, clock)
    assert runtime.scheduler is not None
    log = await runtime.new_session(title="schedule-target")
    delivered: list[tuple[str, str, str | None, bool]] = []

    async def fake_prompt(
        name: str, prompt: str, session_id: str | None, new_session: bool
    ) -> None:
        delivered.append((name, prompt, session_id, new_session))

    runtime._run_scheduled_prompt = fake_prompt  # type: ignore[method-assign]
    schedule = runtime.scheduler.create_schedule(
        kind=ScheduleKind.SCHEDULE,
        timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(minutes=1)),
        timezone="UTC",
        payload={
            "name": "早报",
            "prompt": "生成早报",
            "session_id": str(log.session_id),
            "new_session": False,
            "max_runs": 1,
        },
    )
    await runtime.lifecycle.start()
    clock.advance(60)
    await runtime.reminders.tick()
    for _ in range(5):
        await asyncio.sleep(0)

    triggers = runtime.scheduler.list_triggers(kind=ScheduleKind.SCHEDULE)
    assert len(triggers) == 1
    assert triggers[0].status is TriggerStatus.PROCESSED
    assert delivered == [("早报", "生成早报", str(log.session_id), False)]
    updated = runtime.scheduler.get_schedule(schedule.id)
    assert updated is not None
    for _ in range(100):
        if updated.status is ScheduleStatus.CANCELLED:
            break
        await asyncio.sleep(0.01)
        refreshed = runtime.scheduler.get_schedule(schedule.id)
        assert refreshed is not None
        updated = refreshed
    assert updated.status is ScheduleStatus.CANCELLED
    await runtime.close()


async def test_schedule_trigger_without_prompt_fails(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    runtime = await _runtime(tmp_path, clock)
    assert runtime.scheduler is not None
    runtime.scheduler.create_schedule(
        kind=ScheduleKind.SCHEDULE,
        timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(minutes=1)),
        timezone="UTC",
        payload={"name": "空任务"},
    )
    await runtime.lifecycle.start()
    clock.advance(60)
    await runtime.reminders.tick()

    triggers = runtime.scheduler.list_triggers(kind=ScheduleKind.SCHEDULE)
    assert len(triggers) == 1
    assert triggers[0].status is TriggerStatus.FAILED
    await runtime.close()


async def test_timer_fired_wakes_session(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    runtime = await _runtime(tmp_path, clock)
    calls: list[tuple[str, str]] = []

    async def fake_send(target: str, text: str, *, from_session: str | None = None) -> dict:
        calls.append((target, text))
        return {"ok": True}

    runtime.send_session_message = fake_send  # type: ignore[method-assign]
    timer = SimpleNamespace(id="tmr_1", label="喝水", session_id="s_target")
    await runtime._run_timer_fired(timer)
    assert calls == [("s_target", "计时器到点：喝水")]
    await runtime.close()
