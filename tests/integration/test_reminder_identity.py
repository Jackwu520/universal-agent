"""提醒的身份与三个时刻。

P0 只做一件事：让到点的通知**说得清自己是谁、是第几次响、本来该几点响**。
这不是可靠投递——`mark_fired` 已落盘而 `emit` 未达的那个窗口依然会丢通知，
模块文档里写得很清楚。所以下面既有"身份确实稳定"的断言，也有"原有通知行为
一个字都没变"的断言：加字段不许改变任何人已经依赖的东西。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.platform.infrastructure.scheduler.reminders import (
    EVENT_NOTICE,
    ReminderKind,
    ReminderNotice,
    ReminderScheduler,
    ReminderStore,
)

START = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)


def _clock() -> FrozenClock:
    return FrozenClock(start=START)


class _Capture:
    def __init__(self) -> None:
        self.notices: list[ReminderNotice] = []

    async def __call__(self, payload: object) -> None:
        assert isinstance(payload, ReminderNotice)
        self.notices.append(payload)


def _scheduler(tmp_path: Path, clock: FrozenClock) -> tuple[ReminderScheduler, _Capture]:
    bus = TypedEventBus()
    store = ReminderStore(tmp_path / "reminders.json", clock=clock)
    capture = _Capture()
    bus.on(EVENT_NOTICE, capture)
    return ReminderScheduler(store, bus, clock=clock, interval_s=9999), capture


async def test_notice_carries_stable_reminder_identity(tmp_path: Path) -> None:
    """`reminder_id` 就是存储里那条提醒的 id——两处对不上，身份就没有意义。"""
    clock = _clock()
    scheduler, capture = _scheduler(tmp_path, clock)
    created = scheduler.store.create("开会", due_at=START + timedelta(minutes=1))

    clock.advance(60)
    await scheduler.tick()

    assert len(capture.notices) == 1
    assert capture.notices[0].reminder_id == created.id
    assert capture.notices[0].fire_count == 1


async def test_recurring_batches_increment(tmp_path: Path) -> None:
    """周期提醒的批次号严格递增，且 `fire_key` 因此唯一。"""
    clock = _clock()
    scheduler, capture = _scheduler(tmp_path, clock)
    scheduler.store.create(
        "喝水",
        due_at=START + timedelta(minutes=1),
        kind=ReminderKind.RECURRING,
        interval=timedelta(minutes=10),
    )

    clock.advance(60)
    await scheduler.tick()  # 第 1 次
    clock.advance(600)
    await scheduler.tick()  # 第 2 次

    assert [n.fire_count for n in capture.notices] == [1, 2]
    assert len({n.fire_key for n in capture.notices}) == 2


async def test_three_times_are_distinguishable(tmp_path: Path) -> None:
    """原计划时刻 / 实际触发时刻 / 下一次 due 是三个不同的值。

    用"晚了 90 秒才轮询到"的场景来验证：如果实现拿 `updated.due_at` 当计划时刻，
    `scheduled_for` 会等于 `next_due_at`（10:00），而已过去的那次是 08:01——
    这个错误在实际日志里看起来完全正常，只有断言能抓住。
    """
    clock = _clock()
    scheduler, capture = _scheduler(tmp_path, clock)
    planned = START + timedelta(minutes=1)
    scheduler.store.create(
        "喝水",
        due_at=planned,
        kind=ReminderKind.RECURRING,
        interval=timedelta(minutes=59),
    )

    # 轮询晚了 90 秒才跑到。
    clock.advance(90)
    await scheduler.tick()

    notice = capture.notices[0]
    assert notice.scheduled_for == planned, "计划时刻必须是 mark_fired 之前的 due_at"
    assert notice.fired_at == START + timedelta(seconds=90)
    assert notice.fired_at > notice.scheduled_for
    assert notice.next_due_at is not None
    assert notice.next_due_at > notice.fired_at


async def test_one_shot_has_no_next_due(tmp_path: Path) -> None:
    """一次性提醒没有"下一次"：写一个假的下次时刻比写 None 更容易误导。"""
    clock = _clock()
    scheduler, capture = _scheduler(tmp_path, clock)
    scheduler.store.create("交材料", due_at=START + timedelta(minutes=1))

    clock.advance(60)
    await scheduler.tick()

    assert capture.notices[0].next_due_at is None


async def test_existing_notice_behaviour_is_unchanged(tmp_path: Path) -> None:
    """原有的东西一个字都没变：`text` 是原文，`source` 仍是 `reminder`。

    CLI 与前端都靠 `text` / `source` 这两个字段工作（duck typing）。加身份字段
    不许改动它们的取值——否则"加了个 ID"会变成"通知不显示了"。
    """
    clock = _clock()
    scheduler, capture = _scheduler(tmp_path, clock)
    scheduler.store.create("  开会  ", due_at=START + timedelta(minutes=1))

    clock.advance(60)
    await scheduler.tick()

    notice = capture.notices[0]
    assert notice.text == "开会", "文本仍是去掉首尾空白后的原文"
    assert notice.source == "reminder"


async def test_identity_survives_restart(tmp_path: Path) -> None:
    """重启后 id 不变、批次不丢：身份来自持久化的记录，不是内存里的随机数。"""
    clock = _clock()
    scheduler, _capture = _scheduler(tmp_path, clock)
    created = scheduler.store.create("开会", due_at=START + timedelta(hours=3))

    reopened = ReminderStore(tmp_path / "reminders.json", clock=clock)
    reopened.load()
    again = reopened.get(created.id)

    assert again is not None
    assert again.id == created.id
    assert again.fire_count == created.fire_count


async def test_mark_fired_before_emit_can_lose_the_notice(tmp_path: Path) -> None:
    """**已知且未修复**的窗口：标记落盘后崩溃，通知永久丢失。

    这条测试故意把"缺陷"写成断言，因为它是本期交付边界的一部分：P0 只加身份，
    不做可靠投递。等到 P1-B 引入 ack 队列时，这条测试会失败——那时它就该被
    改写成"重启后重放未 ack 的通知"。在那之前，它是一份会说话的证据。
    """
    clock = _clock()
    store = ReminderStore(tmp_path / "reminders.json", clock=clock)
    created = store.create("开会", due_at=START + timedelta(minutes=1))

    # 标记成功落盘（真实进程在这里被 kill）。
    store.mark_fired(created.id, fired_at=START + timedelta(minutes=1))

    # 重启：没有任何地方记得"有一条通知该发"。
    reopened = ReminderStore(tmp_path / "reminders.json", clock=clock)
    reopened.load()
    assert reopened.due_now(now=START + timedelta(minutes=5)) == []
    assert reopened.get(created.id) is not None
    assert reopened.get(created.id).done is True  # type: ignore[union-attr]
