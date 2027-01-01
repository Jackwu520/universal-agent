"""TASK-09 统一通知体系确定性测试。

全部使用受控时钟 + 内存渠道，无真实外部投递；普通通知零模型调用。
覆盖任务书验收点 1-19 的机制层。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from universal_agent.notification.contracts import (
    DeliveryState,
    NoticeAction,
    NoticePriority,
    NoticeSource,
    NoticeType,
    Sensitivity,
    build_dedupe_key,
)
from universal_agent.notification.service import (
    DeliveryOutcome,
    NoticeRequest,
    NotificationService,
)
from universal_agent.notification.store import (
    ChannelConfig,
    NotificationStore,
)


class FakeChannel:
    def __init__(
        self,
        name: str,
        *,
        supports_confirm: bool = False,
        fail: bool = False,
        accepted: bool = True,
    ) -> None:
        self._name = name
        self._supports_confirm = supports_confirm
        self._fail = fail
        self._accepted = accepted
        self.calls: list[tuple[str, str]] = []

    @property
    def name(self) -> str:
        return self._name

    def supports_confirmation(self) -> bool:
        return self._supports_confirm

    async def deliver(self, notification: Any, content: str) -> DeliveryOutcome:
        self.calls.append((notification.id, content))
        if self._fail:
            raise RuntimeError("channel boom")
        return DeliveryOutcome(
            accepted=self._accepted,
            confirmed=self._supports_confirm and self._accepted,
            detail="fake",
        )


def _svc(tmp_path: Path, **kwargs: Any) -> tuple[NotificationService, NotificationStore]:
    store = NotificationStore(tmp_path)
    return NotificationService(store, **kwargs), store


def _req(**overrides: Any) -> NoticeRequest:
    base = dict(
        source=NoticeSource.TASK,
        type=NoticeType.TASK_COMPLETED,
        title="任务完成",
        body="任务已成功完成",
        priority=NoticePriority.P2,
        attention={"status": "emitted"},
    )
    base.update(overrides)
    if "type_" in base:
        base["type"] = base.pop("type_")
    return NoticeRequest(**base)


# —— 1. 生成 / 持久化 / 去重 ——


@pytest.mark.asyncio
async def test_notice_persisted_before_delivery(tmp_path: Path) -> None:
    channel = FakeChannel("inapp", supports_confirm=True)
    svc, _store = _svc(tmp_path)
    svc.register_channel(channel)
    note = await svc.raise_notice(_req(channels=["inapp"]))
    assert note is not None
    # 投递后状态正确，且记录已落盘（重载可见）
    assert note.delivery is DeliveryState.DELIVERED
    reloaded = NotificationStore(tmp_path)
    assert reloaded.get(note.id) is not None
    assert len(channel.calls) == 1


@pytest.mark.asyncio
async def test_duplicate_event_does_not_create_duplicate_notice(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp"))
    first = await svc.raise_notice(_req(task_id="t1", channels=["inapp"]))
    second = await svc.raise_notice(_req(task_id="t1", channels=["inapp"]))
    assert first is not None
    assert second is None
    assert len(svc.list_notifications()) == 1


@pytest.mark.asyncio
async def test_dedupe_discriminator_separates_same_type(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp"))
    a = await svc.raise_notice(_req(task_id="t1", discriminator="a", channels=["inapp"]))
    b = await svc.raise_notice(_req(task_id="t1", discriminator="b", channels=["inapp"]))
    assert a is not None and b is not None
    assert len(svc.list_notifications()) == 2


# —— 2. 投递状态语义 ——


@pytest.mark.asyncio
async def test_submitted_vs_delivered_semantics(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp", supports_confirm=False))
    note = await svc.raise_notice(_req(channels=["inapp"]))
    assert note is not None
    # 无确认能力的渠道：提交后标 delivery_unknown，不谎称送达
    assert note.delivery is DeliveryState.DELIVERY_UNKNOWN
    assert svc.confirm_delivery(note.id, channel="inapp", confirmed=True) is True
    assert svc.get_notification(note.id).delivery is DeliveryState.DELIVERED


@pytest.mark.asyncio
async def test_channel_failure_is_isolated(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    svc.register_channel(FakeChannel("broken", fail=True))
    good = FakeChannel("good", supports_confirm=True)
    svc.register_channel(good)
    note = await svc.raise_notice(_req(channels=["broken", "good"]))
    assert note is not None
    assert len(good.calls) == 1  # 坏渠道不影响好渠道
    assert any(a.channel == "broken" and a.error for a in note.attempts)


@pytest.mark.asyncio
async def test_failed_notice_can_be_manually_resent(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    bad = FakeChannel("bad", accepted=False)
    svc.register_channel(bad)
    note = await svc.raise_notice(_req(channels=["bad"]))
    assert note is not None and note.delivery is DeliveryState.FAILED
    good = FakeChannel("good", supports_confirm=True)
    svc.register_channel(good)
    # 重发：改渠道配置后重投
    svc._store.update(note.model_copy(update={"channels": ["good"]}))
    assert await svc.retry_failed(note.id) is True
    assert svc.get_notification(note.id).delivery is DeliveryState.DELIVERED
    assert len(good.calls) == 1


# —— 3. 离线恢复 ——


@pytest.mark.asyncio
async def test_pending_notice_recovered_and_redelivered(tmp_path: Path) -> None:
    channel = FakeChannel("inapp", supports_confirm=True)
    svc, store = _svc(tmp_path)
    svc.register_channel(channel)
    # 模拟进程中断：直接落一条 PENDING 通知（未投递）
    from universal_agent.notification.contracts import Notification

    note = Notification(
        id="n_pending",
        source=NoticeSource.REMINDER,
        type=NoticeType.REMINDER_DUE,
        priority=NoticePriority.P2,
        title="提醒",
        body="该喝水了",
        dedupe_key=build_dedupe_key(
            NoticeSource.REMINDER, NoticeType.REMINDER_DUE, discriminator="water"
        ),
        created_at=datetime.now(UTC),
        channels=["inapp"],
        delivery=DeliveryState.PENDING,
    )
    store.put_new(note)
    # 新进程：重载 store + 服务，执行恢复
    svc2 = NotificationService(NotificationStore(tmp_path))
    svc2.register_channel(channel)
    stats = await svc2.recover()
    assert stats["pending"] >= 1
    assert stats["redelivered"] >= 1
    assert svc2.get_notification("n_pending").delivery is DeliveryState.DELIVERED


@pytest.mark.asyncio
async def test_expired_notice_not_redelivered(tmp_path: Path) -> None:
    channel = FakeChannel("inapp")
    svc, store = _svc(tmp_path)
    svc.register_channel(channel)
    from universal_agent.notification.contracts import Notification

    note = Notification(
        id="n_expired",
        source=NoticeSource.REMINDER,
        type=NoticeType.REMINDER_DUE,
        priority=NoticePriority.P2,
        title="过期提醒",
        body="old",
        dedupe_key="expired|k",
        created_at=datetime.now(UTC) - timedelta(days=2),
        expires_at=datetime.now(UTC) - timedelta(days=1),
        channels=["inapp"],
        delivery=DeliveryState.PENDING,
    )
    store.put_new(note)
    svc2 = NotificationService(NotificationStore(tmp_path))
    svc2.register_channel(channel)
    await svc2.recover()
    assert svc2.get_notification("n_expired").delivery is DeliveryState.EXPIRED
    assert len(channel.calls) == 0


# —— 4. 注意力管理 ——


@pytest.mark.asyncio
async def test_producer_suppression_respected_without_double_count(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp"))
    # 产出方（heartbeat）已判 dnd 抑制 → 统一层尊重，不创建通知
    note = await svc.raise_notice(
        _req(
            source=NoticeSource.HEARTBEAT,
            type=NoticeType.HEARTBEAT_FINDING,
            attention={"status": "suppressed", "reason": "dnd"},
            channels=["inapp"],
        )
    )
    assert note is None
    assert len(svc.list_notifications()) == 0


@pytest.mark.asyncio
async def test_similar_cooldown_suppresses_duplicate(tmp_path: Path) -> None:
    svc, store = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp"))
    prefs = store.preferences().model_copy(update={"similar_cooldown_s": 3600})
    store.set_preferences(prefs)
    a = await svc.raise_notice(
        _req(attention={"status": "emitted", "cooldown_key": "topic:x"}, channels=["inapp"])
    )
    b = await svc.raise_notice(
        _req(attention={"status": "emitted", "cooldown_key": "topic:x"}, channels=["inapp"])
    )
    assert a is not None
    assert b is None
    assert len(svc.list_notifications()) == 1


@pytest.mark.asyncio
async def test_proactive_daily_limit_enforced(tmp_path: Path) -> None:
    svc, store = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp"))
    prefs = store.preferences().model_copy(update={"proactive_daily_limit": 2})
    store.set_preferences(prefs)
    for i in range(3):
        note = await svc.raise_notice(
            _req(
                source=NoticeSource.PROACTIVE,
                type=NoticeType.PROACTIVE_SUGGESTION,
                discriminator=str(i),
                attention={"status": "emitted"},
                channels=["inapp"],
            )
        )
        if i < 2:
            assert note is not None
        else:
            assert note is None  # 第三次超过每日建议上限


@pytest.mark.asyncio
async def test_master_switch_off_suppresses_all(tmp_path: Path) -> None:
    svc, store = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp"))
    store.set_preferences(store.preferences().model_copy(update={"master_enabled": False}))
    assert await svc.raise_notice(_req(channels=["inapp"])) is None


# —— 5. 用户反馈 / 隐私 ——


@pytest.mark.asyncio
async def test_feedback_states_independent_of_delivery(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp", supports_confirm=True))
    note = await svc.raise_notice(_req(channels=["inapp"]))
    assert note is not None
    assert svc.feedback(note.id, NoticeAction.MARK_READ) is True
    assert svc.feedback(note.id, NoticeAction.CONFIRM_RECEIVED) is True
    fb = svc.get_notification(note.id).feedback
    assert fb.read and fb.confirmed_received
    # 已读/确认都不改变投递状态，也不构成批准
    assert svc.get_notification(note.id).delivery is DeliveryState.DELIVERED
    assert fb.approved is None


@pytest.mark.asyncio
async def test_read_during_delivery_survives_late_channel_and_restart(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    waiting = asyncio.Event()
    release = asyncio.Event()

    class SlowChannel(FakeChannel):
        async def deliver(self, notification: Any, content: str) -> DeliveryOutcome:
            waiting.set()
            await release.wait()
            return await super().deliver(notification, content)

    svc.register_channel(SlowChannel("inapp", supports_confirm=True))
    sending = asyncio.create_task(svc.raise_notice(_req(channels=["inapp"])))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=2)
        note = svc.list_notifications()[0]
        assert note.delivery is DeliveryState.PENDING
        assert svc.feedback(note.id, NoticeAction.MARK_READ)
    finally:
        release.set()
        await sending
    saved = NotificationStore(tmp_path).get(note.id)
    assert saved and saved.feedback.read and saved.feedback.read_at
    assert saved.delivery is DeliveryState.DELIVERED
    assert saved.feedback.approved is None and len(saved.attempts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["retry", "snooze"])
async def test_batch_delivery_rechecks_read_delete_and_reschedule(
    tmp_path: Path, kind: str
) -> None:
    waiting, release = asyncio.Event(), asyncio.Event()

    class DelayedChannel(FakeChannel):
        async def deliver(self, notification: Any, content: str) -> DeliveryOutcome:
            waiting.set()
            await release.wait()
            return await super().deliver(notification, content)

    svc, store = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp", supports_confirm=True))
    for i in range(4):
        note = await svc.raise_notice(_req(task_id=f"t{i}", channels=["inapp"]))
        assert note is not None
        if kind == "retry":
            store.update(
                note.model_copy(
                    update={
                        "delivery": DeliveryState.FAILED,
                        "next_retry_at": datetime.now(UTC) - timedelta(minutes=1),
                    }
                )
            )
        else:
            assert svc.feedback(note.id, NoticeAction.SNOOZE, {"seconds": -1})

    first, read, deleted, later = store.list_all()
    channel = DelayedChannel("inapp", supports_confirm=True)
    svc.register_channel(channel)
    process = svc.process_retries if kind == "retry" else svc.process_snoozes
    running = asyncio.create_task(process())
    try:
        await asyncio.wait_for(waiting.wait(), timeout=2)
        assert svc.feedback(read.id, NoticeAction.MARK_READ)
        assert svc.feedback(deleted.id, NoticeAction.DELETE)
        if kind == "retry":
            store.update(
                later.model_copy(update={"next_retry_at": datetime.now(UTC) + timedelta(hours=1)})
            )
        else:
            assert svc.feedback(later.id, NoticeAction.SNOOZE, {"seconds": 3600})
    finally:
        release.set()
    assert await running == {"processed": 2}
    assert [item[0] for item in channel.calls] == [first.id, read.id]
    restored = NotificationStore(tmp_path)
    assert restored.get(deleted.id) is None
    saved = restored.get(read.id)
    assert saved is not None and saved.feedback.read and saved.delivery is DeliveryState.DELIVERED
    postponed = restored.get(later.id)
    assert postponed is not None
    due = postponed.next_retry_at if kind == "retry" else postponed.feedback.snoozed_until
    assert due is not None and due > datetime.now(UTC)
    assert not restored.retry_due() and not restored.snoozed_due()


@pytest.mark.asyncio
async def test_notification_failed_writes_leave_no_phantom_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, store = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp"))
    first = await svc.raise_notice(_req(channels=["inapp"]))
    assert first is not None
    second = _req(channels=["inapp"], discriminator="retry-after-io")

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("fixture: storage unavailable")

    with monkeypatch.context() as fault:
        fault.setattr("universal_agent.notification.store._atomic_write_text", fail)
        with pytest.raises(OSError):
            svc.feedback(first.id, NoticeAction.MARK_READ)
        with pytest.raises(OSError):
            store.delete(first.id)
        with pytest.raises(OSError):
            await svc.raise_notice(second)
        assert store.get_by_dedupe(first.dedupe_key) == first
        assert store.list_all() == NotificationStore(tmp_path).list_all() == [first]
    assert await svc.raise_notice(second) is not None
    assert len(NotificationStore(tmp_path).list_all()) == 2


@pytest.mark.asyncio
async def test_sensitive_content_masked_for_untrusted_channel(tmp_path: Path) -> None:
    svc, store = _svc(tmp_path)
    ch = FakeChannel("third_party")
    svc.register_channel(ch)
    store.put_channel(ChannelConfig(name="third_party", config={"trusted": False}))
    note = await svc.raise_notice(
        _req(
            sensitivity=Sensitivity.SENSITIVE,
            body="这是敏感正文 secret=abc",
            channels=["third_party"],
        )
    )
    assert note is not None
    _, content = ch.calls[0]
    assert "敏感正文" not in content
    assert "secret" not in content
    assert "脱敏" in content


# —— 6. 每日汇总 ——


@pytest.mark.asyncio
async def test_digest_default_off_and_deterministic(tmp_path: Path) -> None:
    svc, store = _svc(tmp_path)
    assert svc.build_digest() is None  # 默认关闭
    store.set_preferences(store.preferences().model_copy(update={"digest_enabled": True}))
    svc.register_channel(FakeChannel("inapp"))
    await svc.raise_notice(_req(channels=["inapp"]))
    digest = svc.build_digest(now=datetime.now(UTC))
    assert digest is not None
    assert digest.type is NoticeType.DAILY_DIGEST
    assert "task_completed" in digest.body


# —— 7. 有界保留 ——


def test_prune_bounded_history(tmp_path: Path) -> None:
    _unused_svc, store = _svc(tmp_path)
    from universal_agent.notification.contracts import Notification

    old = Notification(
        id="n_old",
        source=NoticeSource.TASK,
        type=NoticeType.TASK_COMPLETED,
        priority=NoticePriority.P2,
        title="old",
        body="old",
        dedupe_key="old|k",
        created_at=datetime.now(UTC) - timedelta(days=200),
    )
    store.put_new(old)
    assert store.prune() == 1
    assert store.get("n_old") is None


# —— 8. 来源接入调用链（notice_bus 桥接 / 审批 / 任务状态） ——


def test_build_notification_service_bridges_notice_bus(tmp_path: Path) -> None:
    """既有 notice_bus 产出点（提醒/心跳/任务/命令）必须真实转成统一通知。"""
    from universal_agent.agent.runtime_events import (
        EVENT_NOTICE,
        NoticeRaised,
    )
    from universal_agent.bootstrap.notification_wiring import build_notification_service
    from universal_agent.kernel.bus import TypedEventBus

    bus = TypedEventBus()
    svc = build_notification_service(tmp_path, bus)
    # 模拟一个既有产出方发 notice（心跳）
    asyncio.run(bus.emit(EVENT_NOTICE, NoticeRaised(text="心跳发现异常", source="heartbeat")))
    notes = svc.list_notifications()
    assert any(n.source.value == "heartbeat" for n in notes), "心跳 notice 必须进统一通知中心"


def test_bridge_does_not_loop_on_unified_relay(tmp_path: Path) -> None:
    """统一通知桥接回 notice_bus 后不能被再次转回统一通知（防循环）。"""
    from universal_agent.agent.runtime_events import (
        EVENT_NOTICE,
        NoticeRaised,
    )
    from universal_agent.bootstrap.notification_wiring import build_notification_service
    from universal_agent.kernel.bus import TypedEventBus

    bus = TypedEventBus()
    svc = build_notification_service(tmp_path, bus)
    # 模拟 inapp 渠道 relay 回 notice_bus 的特殊 source
    asyncio.run(
        bus.emit(
            EVENT_NOTICE, NoticeRaised(text="统一通知回投", source="unified_notification:task")
        )
    )
    assert len(svc.list_notifications()) == 0, "relay 回投不得再次创建通知"


@pytest.mark.asyncio
async def test_approval_notice_emitted_on_request(tmp_path: Path) -> None:
    """后台审批请求必须产生持久化通知（P1，带可信入口动作）。"""
    from universal_agent.bootstrap.notification_wiring import emit_approval_notice
    from universal_agent.notification.contracts import NoticeType

    svc, _ = _svc(tmp_path)
    await emit_approval_notice(
        svc,
        approval_id="apr1",
        session_id="s1",
        task_id="t1",
        title="审批请求",
        body="写文件需要批准",
    )
    notes = svc.list_notifications()
    assert len(notes) == 1
    note = notes[0]
    assert note.type is NoticeType.APPROVAL_REQUESTED
    assert note.priority is NoticePriority.P1
    assert note.approval_id == "apr1"
    assert "open_approval" in [a.value for a in note.actions]


@pytest.mark.asyncio
async def test_task_blocked_and_failed_notice(tmp_path: Path) -> None:
    """任务完成/失败/阻塞三类状态都能产出对应类型通知。"""
    from universal_agent.bootstrap.notification_wiring import emit_task_notice
    from universal_agent.notification.contracts import NoticeType

    svc, _ = _svc(tmp_path)
    for i, type_ in enumerate(
        [NoticeType.TASK_COMPLETED, NoticeType.TASK_FAILED, NoticeType.TASK_BLOCKED]
    ):
        await emit_task_notice(
            svc,
            task_id=f"t{i}",
            session_id="s1",
            type_=type_,
            title=type_.value,
            body="状态更新",
        )
    notes = svc.list_notifications()
    assert {n.type for n in notes} == {
        NoticeType.TASK_COMPLETED,
        NoticeType.TASK_FAILED,
        NoticeType.TASK_BLOCKED,
    }


@pytest.mark.asyncio
async def test_attention_no_double_count_when_producer_already_counted(tmp_path: Path) -> None:
    """产出方已计入每日上限的通知，统一层不再重复计数（复用 TASK-05 口径）。"""
    svc, _store = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp"))
    # 产出方（heartbeat）已 own 计数，传入 attention 标记
    for i in range(3):
        await svc.raise_notice(
            _req(
                source=NoticeSource.HEARTBEAT,
                type=NoticeType.HEARTBEAT_FINDING,
                discriminator=str(i),
                attention={"status": "emitted", "source": "heartbeat", "counted_by_producer": True},
                channels=["inapp"],
            )
        )
    # 统一层不应因 proactive_daily_limit 抑制 heartbeat（不同来源）
    assert len(svc.list_notifications()) == 3


# —— 9. 免打扰 / 聚合 / 重试 / 稍后提醒 / 汇总 ——


@pytest.mark.asyncio
async def test_dnd_suppresses_normal_but_allows_configured_urgent(tmp_path: Path) -> None:
    svc, store = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp"))
    store.set_preferences(
        store.preferences().model_copy(
            update={"dnd_start": "00:00", "dnd_end": "23:59", "timezone": "UTC"}
        )
    )
    normal = await svc.raise_notice(
        _req(type_=NoticeType.TASK_COMPLETED, channels=["inapp"], attention={"status": "emitted"})
    )
    urgent = await svc.raise_notice(
        _req(
            source=NoticeSource.SYSTEM,
            type_=NoticeType.SECURITY_EVENT,
            priority=NoticePriority.P0,
            channels=["inapp"],
            attention={"status": "emitted", "source": "security"},
        )
    )
    assert normal is None
    assert urgent is not None
    # 用户移除紧急例外后，P0 也必须遵守 DND；模型不能自行突破。
    store.set_preferences(store.preferences().model_copy(update={"dnd_bypass_types": []}))
    assert (
        await svc.raise_notice(
            _req(
                source=NoticeSource.SYSTEM,
                type_=NoticeType.SECURITY_EVENT,
                priority=NoticePriority.P0,
                discriminator="second",
                channels=["inapp"],
                attention={"status": "emitted"},
            )
        )
        is None
    )


@pytest.mark.asyncio
async def test_same_topic_aggregates_without_duplicate_notification(tmp_path: Path) -> None:
    svc, _ = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp"))
    first = await svc.raise_notice(
        _req(
            discriminator="a",
            channels=["inapp"],
            attention={"status": "emitted", "cooldown_key": "topic:heartbeat"},
        )
    )
    second = await svc.raise_notice(
        _req(
            discriminator="b",
            channels=["inapp"],
            attention={"status": "emitted", "cooldown_key": "topic:heartbeat"},
        )
    )
    assert first is not None and second is None
    stored = svc.get_notification(first.id)
    assert stored.aggregated_count == 2
    assert "已聚合 2 条" in stored.body
    assert (
        await svc.raise_notice(
            _req(
                session_id="other",
                title="其他对象的标题",
                channels=["inapp"],
                attention={"status": "emitted", "cooldown_key": "topic:heartbeat"},
            )
        )
        is None
    )
    assert svc.get_notification(first.id) == stored


@pytest.mark.asyncio
async def test_failed_notice_retries_with_backoff_on_tick(tmp_path: Path) -> None:
    channel = FakeChannel("inapp", supports_confirm=True, fail=True)
    svc, store = _svc(tmp_path, retry_backoff_s=5.0)
    svc.register_channel(channel)
    note = await svc.raise_notice(_req(channels=["inapp"]))
    assert note is not None and note.delivery is DeliveryState.FAILED
    assert note.retry_count == 1 and note.next_retry_at is not None
    assert await svc.tick() == {"retries": 0, "snoozes": 0, "digest": 0, "pruned": 0}
    # 模拟退避到期与渠道恢复
    channel._fail = False
    store.update(
        note.model_copy(update={"next_retry_at": datetime.now(UTC) - timedelta(seconds=1)})
    )
    stats = await svc.tick()
    assert stats["retries"] == 1
    assert svc.get_notification(note.id).delivery is DeliveryState.DELIVERED
    assert len(channel.calls) == 2


@pytest.mark.asyncio
async def test_snoozed_notice_redelivered_on_tick(tmp_path: Path) -> None:
    channel = FakeChannel("inapp")
    svc, _store = _svc(tmp_path)
    svc.register_channel(channel)
    note = await svc.raise_notice(_req(channels=["inapp"]))
    assert note is not None
    assert svc.feedback(note.id, NoticeAction.SNOOZE, {"seconds": -1}) is True
    assert await svc.tick() == {"retries": 0, "snoozes": 1, "digest": 0, "pruned": 0}
    stored = svc.get_notification(note.id)
    assert stored.feedback.snoozed_until is None
    assert len(channel.calls) == 2


@pytest.mark.asyncio
async def test_digest_published_once_by_scheduler_tick(tmp_path: Path) -> None:
    svc, store = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp"))
    prefs = store.preferences().model_copy(
        update={"digest_enabled": True, "digest_time": "00:00", "timezone": "UTC"}
    )
    store.set_preferences(prefs)
    await svc.raise_notice(_req(channels=["inapp"]))
    assert await svc.tick() == {"retries": 0, "snoozes": 0, "digest": 1, "pruned": 0}
    assert await svc.tick() == {"retries": 0, "snoozes": 0, "digest": 0, "pruned": 0}
    digests = [n for n in svc.list_notifications() if n.type is NoticeType.DAILY_DIGEST]
    assert len(digests) == 1


# —— 10. 反馈、删除与多端同步 ——


@pytest.mark.asyncio
async def test_mark_unread_and_delete_and_cross_endpoint_sync(tmp_path: Path) -> None:
    svc, _store = _svc(tmp_path)
    svc.register_channel(FakeChannel("inapp"))
    note = await svc.raise_notice(_req(channels=["inapp"]))
    assert note is not None
    assert svc.feedback(note.id, NoticeAction.MARK_READ) is True
    assert svc.feedback(note.id, NoticeAction.MARK_UNREAD) is True
    # 多端查询读到同一份持久化状态
    assert NotificationStore(tmp_path).get(note.id).feedback.read is False
    assert svc.feedback(note.id, NoticeAction.DELETE) is True
    assert svc.get_notification(note.id) is None
    assert NotificationStore(tmp_path).get(note.id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("scan_disabled", [False, True])
async def test_snoozed_pending_notice_after_channel_reenabled(
    tmp_path: Path, restart: bool, scan_disabled: bool
) -> None:
    channel = FakeChannel("plugin_x", supports_confirm=True)
    svc, _ = _svc(tmp_path)
    svc.register_channel(channel)
    assert svc.enable_channel(channel.name, False)
    note = await svc.raise_notice(_req(channels=[channel.name]))
    assert note is not None and note.delivery is DeliveryState.PENDING and not channel.calls
    assert svc.feedback(note.id, NoticeAction.MARK_READ)
    assert svc.feedback(note.id, NoticeAction.SNOOZE, {"seconds": -1})
    if scan_disabled:
        assert (await svc.tick())["snoozes"] == 0
        assert (await svc.recover())["snooze_processed"] == 0
        deferred = NotificationStore(tmp_path).get(note.id)
        assert deferred is not None and deferred.feedback.snoozed_until is not None
        assert not channel.calls
    assert svc.enable_channel(channel.name, True)
    if restart:
        svc, _ = _svc(tmp_path)
        svc.register_channel(channel)
        await svc.recover()
    else:
        assert (await svc.tick())["snoozes"] == 1
    assert (await svc.tick())["snoozes"] == 0
    svc, _ = _svc(tmp_path)
    svc.register_channel(channel)
    await svc.recover()
    assert len(channel.calls) == 1
    stored = NotificationStore(tmp_path).get(note.id)
    assert stored is not None and stored.feedback.read and stored.feedback.snoozed_until is None


@pytest.mark.asyncio
async def test_plugin_channel_can_be_toggled_independently(tmp_path: Path) -> None:
    channel = FakeChannel("plugin_x")
    svc, store = _svc(tmp_path)
    svc.register_channel(channel)
    store.put_channel(ChannelConfig(name="plugin_x", enabled=False))
    assert await svc.raise_notice(_req(discriminator="off", channels=["plugin_x"])) is not None
    assert len(channel.calls) == 0
    assert svc.enable_channel("plugin_x", True) is True
    assert await svc.raise_notice(_req(discriminator="on", channels=["plugin_x"])) is not None
    assert len(channel.calls) == 1
    assert svc.enable_channel("plugin_x", False) is True
    assert await svc.raise_notice(_req(discriminator="off2", channels=["plugin_x"])) is not None
    assert len(channel.calls) == 1


def test_reminder_notice_bridge_dedupes_by_fire_key(tmp_path: Path) -> None:
    """到点提醒走 ReminderNotice；重复投递同一 fire_key 不得创建两条通知。"""
    from universal_agent.bootstrap.notification_wiring import build_notification_service
    from universal_agent.kernel.bus import TypedEventBus
    from universal_agent.scheduler.contracts import ReminderNotice

    bus = TypedEventBus()
    svc = build_notification_service(tmp_path, bus)
    now = datetime.now(UTC)
    payload = ReminderNotice(
        text="该喝水了",
        reminder_id="r1",
        fire_count=1,
        scheduled_for=now,
        fired_at=now,
        trigger_id="trig1",
    )
    asyncio.run(bus.emit("agent/notice", payload))
    asyncio.run(bus.emit("agent/notice", payload))
    notes = [n for n in svc.list_notifications() if n.type is NoticeType.REMINDER_DUE]
    assert len(notes) == 1
    assert notes[0].body == "该喝水了"
    assert notes[0].event_id == "trig1"


@pytest.mark.asyncio
async def test_notice_feedback_never_grants_approval(tmp_path: Path) -> None:
    """普通通知反馈只表达意图；真正的权限变化仍由 TASK-08 可信入口执行。"""
    from universal_agent.bootstrap.notification_wiring import emit_approval_notice
    from universal_agent.kernel.clock import FrozenClock
    from universal_agent.security.contracts import (
        ApprovalStatus,
        RiskLevel,
    )
    from universal_agent.security.permission import (
        ApprovalRequest,
        DangerLevel,
        PermissionMode,
        Policy,
    )
    from universal_agent.security.service import AuthorizationService

    clock = FrozenClock(datetime.now(UTC))
    auth = AuthorizationService(
        tmp_path / ".ua" / "authorization.json", clock, Policy(mode=PermissionMode.ASK)
    )
    request = ApprovalRequest(
        session_id="s1",
        tool_call_id="call_1",
        tool="write_file",
        arguments={"path": "a.txt", "content": "x"},
        danger=DangerLevel.WRITE,
        reason="notice feedback test",
    )
    record = await auth.request_approval(request, risk=RiskLevel.R2)

    svc, _ = _svc(tmp_path)
    await emit_approval_notice(
        svc,
        approval_id=record.id,
        session_id=record.session_id,
        task_id=None,
        title="审批请求",
        body="写文件需要批准",
    )
    note = svc.list_notifications()[0]
    assert svc.feedback(note.id, NoticeAction.MARK_READ) is True
    assert svc.feedback(note.id, NoticeAction.CONFIRM_RECEIVED) is True
    assert svc.feedback(note.id, NoticeAction.OPEN_APPROVAL) is True

    assert auth.get_approval(record.id).status is ApprovalStatus.PENDING
    assert [item.id for item in auth.pending_approvals()] == [record.id]
    assert note.feedback.approved is None
