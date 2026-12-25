"""P2-1：进程内计时器（TimerRegistry + timer_* 工具）与 notify_send。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from universal_agent.kernel.clock import FrozenClock
from universal_agent.notification.service import (
    DeliveryOutcome,
    NotificationService,
)
from universal_agent.notification.store import NotificationStore
from universal_agent.notification.tools import build_notify_tools
from universal_agent.scheduler.timers import (
    Timer,
    TimerRegistry,
    build_timer_tools,
)
from universal_agent.tool.types import ToolContext, ToolDefinition

START = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)


class FakeChannel:
    def __init__(self, name: str) -> None:
        self._name = name
        self.calls: list[tuple[str, str]] = []

    @property
    def name(self) -> str:
        return self._name

    def supports_confirmation(self) -> bool:
        return False

    async def deliver(self, notification: Any, content: str) -> DeliveryOutcome:
        self.calls.append((notification.id, content))
        return DeliveryOutcome(accepted=True, confirmed=False, detail="fake")


def _ctx(services: dict[str, Any] | None = None) -> ToolContext:
    return ToolContext(session_id="s_main", turn=0, step=0, services=services or {})


def _timer_tools() -> dict[str, ToolDefinition]:
    return {tool.name: tool for tool in build_timer_tools()}


def _notify_tools() -> dict[str, ToolDefinition]:
    return {tool.name: tool for tool in build_notify_tools()}


# ---------------------------------------------------------------- TimerRegistry


@pytest.mark.asyncio
async def test_timer_countdown_callback_and_cleanup() -> None:
    clock = FrozenClock(start=START)
    fired: list[Timer] = []
    registry = TimerRegistry(clock=clock, on_fire=fired.append)

    async def run() -> None:
        snapshot = registry.start("countdown", 1, label="泡茶", session_id="s1")
        assert snapshot["mode"] == "countdown"
        assert snapshot["label"] == "泡茶"
        assert len(registry.list_timers()) == 1
        await asyncio.sleep(1.1)

    await asyncio.wait_for(run(), timeout=3.0)
    assert [timer.label for timer in fired] == ["泡茶"]
    assert fired[0].session_id == "s1"
    assert registry.list_timers() == []


def test_timer_registry_validation_and_stop() -> None:
    clock = FrozenClock(start=START)
    registry = TimerRegistry(clock=clock)
    with pytest.raises(ValueError):
        registry.start("bogus", 10)
    with pytest.raises(ValueError):
        registry.start("countdown", 0)

    snap = registry.start("countup", 120, label="正计时")
    assert snap["active"] is True
    timer_id = str(snap["id"])
    count, status = registry.stop(timer_id)
    assert (count, status) == (1, "stopped")
    assert registry.stop(timer_id) == (0, "not_found")
    assert registry.stop(None) == (0, "empty")


def test_timer_registry_max_limit() -> None:
    registry = TimerRegistry(clock=FrozenClock(start=START), max_timers=1)
    registry.start("countup", 10)
    with pytest.raises(ValueError):
        registry.start("countup", 10)


@pytest.mark.asyncio
async def test_timer_run_countdown_invokes_callback() -> None:
    fired: list[Timer] = []
    registry = TimerRegistry(clock=FrozenClock(start=START), on_fire=fired.append)
    timer = Timer(
        id="tmr_x",
        label="到点",
        mode="countdown",
        seconds=0,
        started_at=START,
        session_id="s1",
    )
    await registry._run_countdown(timer)
    assert fired == [timer]
    assert timer.stopped is True


# ---------------------------------------------------------------- timer_* 工具


@pytest.mark.asyncio
async def test_timer_tools_lifecycle() -> None:
    registry = TimerRegistry(clock=FrozenClock(start=START))
    tools = _timer_tools()
    ctx = _ctx({"timers": registry})

    started = await tools["start_timer"].handler(
        ctx, tools["start_timer"].args_model(mode="countdown", seconds=60, label="等水开")
    )
    assert started.is_error is not True
    timer_id = started.value["timer"]["id"]
    assert started.value["timer"]["mode"] == "countdown"
    assert "等水开" in started.content

    listed = await tools["timer_list"].handler(ctx, tools["timer_list"].args_model())
    assert listed.value["count"] == 1
    assert timer_id in listed.content

    stopped = await tools["stop_timer"].handler(ctx, tools["stop_timer"].args_model(id=timer_id))
    assert stopped.is_error is not True
    assert stopped.value == {"stopped": 1}

    missing = await tools["stop_timer"].handler(
        ctx, tools["stop_timer"].args_model(id="tmr_missing")
    )
    assert missing.is_error is True

    empty_stop = await tools["stop_timer"].handler(ctx, tools["stop_timer"].args_model())
    assert empty_stop.is_error is not True
    assert empty_stop.value == {"stopped": 0}

    empty_list = await tools["timer_list"].handler(ctx, tools["timer_list"].args_model())
    assert empty_list.value == {"count": 0, "timers": []}


# ---------------------------------------------------------------- notify_send


@pytest.mark.asyncio
async def test_notify_send_creates_distinct_notifications(tmp_path: Path) -> None:
    store = NotificationStore(tmp_path)
    service = NotificationService(store, clock=lambda: START)
    channel = FakeChannel("inapp")
    service.register_channel(channel)
    tools = _notify_tools()
    ctx = _ctx({"notifications": service})

    first = await tools["notify_send"].handler(
        ctx, tools["notify_send"].args_model(title="任务完成", body="数据已导出")
    )
    second = await tools["notify_send"].handler(
        ctx, tools["notify_send"].args_model(title="任务完成", body="数据已导出")
    )
    assert first.is_error is not True and second.is_error is not True
    assert first.value["delivered"] is True and second.value["delivered"] is True
    assert first.value["id"] != second.value["id"]
    assert "任务完成" in first.content
    notes = store.list_all()
    assert len(notes) == 2
    assert notes[0].session_id == "s_main"
    assert len(channel.calls) == 2


@pytest.mark.asyncio
async def test_notify_send_suppressed_when_type_disabled(tmp_path: Path) -> None:
    store = NotificationStore(tmp_path)
    prefs = store.preferences()
    store.set_preferences(prefs.model_copy(update={"types_enabled": {"agent_notice": False}}))
    service = NotificationService(store, clock=lambda: START)
    tools = _notify_tools()
    ctx = _ctx({"notifications": service})

    outcome = await tools["notify_send"].handler(
        ctx, tools["notify_send"].args_model(title="标题", body="正文")
    )
    assert outcome.is_error is not True
    assert outcome.value == {"delivered": False, "reason": "suppressed_or_duplicate"}
    assert store.list_all() == []


@pytest.mark.asyncio
async def test_notify_send_without_service_is_unavailable() -> None:
    tools = _notify_tools()
    outcome = await tools["notify_send"].handler(
        _ctx(), tools["notify_send"].args_model(title="标题", body="正文")
    )
    assert outcome.is_error is True
    assert outcome.code == "unavailable"
