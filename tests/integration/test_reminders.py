"""主动提醒能力测试：创建 / 持久化 / 到点触发 / 取消 / 周期 / 不重复 / 权限。

全部用 FrozenClock 控制时间，不靠 sleep 赌运气。每条断言都对应任务书的一条验收标准。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from universal_agent.agent.intelligence.contracts.types import ToolCallBlock
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.extensions.capabilities.contracts.types import ToolContext
from universal_agent.extensions.capabilities.tools.definitions.reminder import (
    build_reminder_tools,
)
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.infrastructure.scheduler.reminders import (
    EVENT_NOTICE,
    ReminderKind,
    ReminderScheduler,
    ReminderStore,
)
from universal_agent.security.policy.permission import PermissionMode, Policy

START = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)


def _clock() -> FrozenClock:
    return FrozenClock(start=START)


# —— 验收 1 / 4 / 5（部分）：创建 + 持久化 + 重启仍在 ——


def test_create_persists_and_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "reminders.json"
    clock = _clock()
    store = ReminderStore(path, clock=clock)
    due = START + timedelta(hours=1)
    created = store.create("开会", due_at=due, kind=ReminderKind.ONCE)

    # 新实例 = 模拟进程重启
    reopened = ReminderStore(path, clock=_clock())
    items = reopened.all()
    assert len(items) == 1
    assert items[0].id == created.id
    assert items[0].text == "开会"
    assert items[0].due_at == due
    assert items[0].done is False


# —— 验收 2 / 3：到点自动触发 + 用户收到通知 + 一次性不重复 ——


async def test_due_fires_notice_once_and_not_again(tmp_path: Path) -> None:
    clock = _clock()
    bus = TypedEventBus()
    store = ReminderStore(tmp_path / "reminders.json", clock=clock)
    scheduler = ReminderScheduler(store, bus, clock=clock, interval_s=9999)

    received: list[str] = []

    async def on_notice(payload: object) -> None:
        text = getattr(payload, "text", None)
        if isinstance(text, str):
            received.append(text)

    bus.on(EVENT_NOTICE, on_notice)
    store.create("提醒开会", due_at=START + timedelta(minutes=5), kind=ReminderKind.ONCE)

    # 未到点：不触发
    assert await scheduler.tick() == 0
    assert received == []

    # 到点：触发一次，用户收到
    clock.advance(300)
    assert await scheduler.tick() == 1
    assert received == ["提醒开会"]

    # 再轮询：一次性提醒已完成，不再触发
    assert await scheduler.tick() == 0
    assert received == ["提醒开会"]

    # 重启后也不重复（完成状态持久化了）
    store2 = ReminderStore(tmp_path / "reminders.json", clock=clock)
    sched2 = ReminderScheduler(store2, bus, clock=clock)
    assert await sched2.tick() == 0
    assert received == ["提醒开会"]


# —— 验收 5：取消后不触发 ——


async def test_cancelled_reminder_never_fires(tmp_path: Path) -> None:
    clock = _clock()
    bus = TypedEventBus()
    store = ReminderStore(tmp_path / "reminders.json", clock=clock)
    scheduler = ReminderScheduler(store, bus, clock=clock)

    received: list[str] = []
    bus.on(EVENT_NOTICE, _collector(received))

    created = store.create("取消我", due_at=START + timedelta(minutes=1))
    assert store.cancel(created.id) is True
    clock.advance(120)
    assert await scheduler.tick() == 0
    assert received == []


def _collector(bucket: list[str]) -> Callable[[object], Awaitable[None]]:
    """返回一个 async 通知收集器（事件总线要求 handler 可 await）。"""

    async def collect(payload: object) -> None:
        text = getattr(payload, "text", None)
        if isinstance(text, str):
            bucket.append(text)

    return collect


# —— 验收 6：周期提醒推进到下一次 ——


async def test_recurring_advances_next_due(tmp_path: Path) -> None:
    clock = _clock()
    bus = TypedEventBus()
    store = ReminderStore(tmp_path / "reminders.json", clock=clock)
    scheduler = ReminderScheduler(store, bus, clock=clock)

    received: list[str] = []
    bus.on(EVENT_NOTICE, _collector(received))

    interval = timedelta(minutes=10)
    created = store.create(
        "检查进度",
        due_at=START + timedelta(minutes=1),
        kind=ReminderKind.RECURRING,
        interval=interval,
    )
    original_due = created.due_at

    clock.advance(60)
    assert await scheduler.tick() == 1
    updated = store.get(created.id)
    assert updated is not None
    assert updated.done is False  # 周期提醒不标记完成
    assert updated.due_at == original_due + interval
    assert updated.fire_count == 1

    # 还没到下个周期：不触发
    assert await scheduler.tick() == 0
    assert len(received) == 1

    # 到下个周期：再触发一次
    clock.advance(600)
    assert await scheduler.tick() == 1
    assert len(received) == 2
    fired = store.get(created.id)
    assert fired is not None and fired.fire_count == 2


# —— 验收 7：轮询轮询不重复（同刻多次 tick 只触发一次）——


async def test_same_moment_polling_fires_once(tmp_path: Path) -> None:
    clock = _clock()
    bus = TypedEventBus()
    store = ReminderStore(tmp_path / "reminders.json", clock=clock)
    scheduler = ReminderScheduler(store, bus, clock=clock)

    received: list[str] = []
    bus.on(EVENT_NOTICE, _collector(received))
    store.create("只响一次", due_at=START + timedelta(minutes=1))

    clock.advance(60)
    for _ in range(5):
        assert await scheduler.tick() <= 1
    assert received == ["只响一次"]


# —— 验收：通知失败不假装成功（handler 抛错被 bus 隔离并记录）——


async def test_notice_failure_is_recorded(tmp_path: Path) -> None:
    clock = _clock()
    bus = TypedEventBus()
    store = ReminderStore(tmp_path / "reminders.json", clock=clock)
    scheduler = ReminderScheduler(store, bus, clock=clock)

    async def broken(_: object) -> None:
        raise RuntimeError("推送失败")

    bus.on(EVENT_NOTICE, broken)
    store.create("会被记失败", due_at=START + timedelta(minutes=1))
    clock.advance(60)
    await scheduler.tick()
    # emit 隔离了 listener 异常，但总线记下失败；调度器把它反映在 last_error。
    assert bus.failures
    assert scheduler.last_error is not None


# —— 验收：修改提醒 ——


def test_update_reminder(tmp_path: Path) -> None:
    clock = _clock()
    store = ReminderStore(tmp_path / "reminders.json", clock=clock)
    created = store.create("旧内容", due_at=START + timedelta(hours=1))
    new_due = START + timedelta(hours=2)
    updated = store.update(created.id, text="新内容", due_at=new_due)
    assert updated.text == "新内容"
    assert updated.due_at == new_due
    reloaded = store.get(created.id)
    assert reloaded is not None and reloaded.text == "新内容"


# —— 安全：工具走现有 ToolExecutor 权限链，readonly 档位被拒 ——


async def test_reminder_tool_respects_permission(tmp_path: Path) -> None:
    clock = _clock()
    bus = TypedEventBus()
    store = ReminderStore(tmp_path / "reminders.json", clock=clock)
    scheduler = ReminderScheduler(store, bus, clock=clock)
    tools = build_reminder_tools(scheduler)
    registry = ToolRegistry()
    registry.extend(tools)

    ctx = ToolContext(
        session_id="s1",
        turn=1,
        step=1,
        services={"reminders": scheduler},
    )
    call = ToolCallBlock(
        id="c1",
        name="reminder_create",
        arguments={"text": "x", "due_at": "2026-12-13T09:00:00"},
    )
    # readonly 档位：WRITE 工具应被拒
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.READONLY), bus=bus)
    run = await executor.run(call, ctx)
    assert run.outcome.is_error is True
    assert run.decision.kind.value == "deny"
    assert store.all() == []  # 没有真的写进去
