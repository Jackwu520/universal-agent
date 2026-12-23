"""提醒触达（Windows Toast）与会话留痕（触发注记写回发起会话）测试。

覆盖阶段 REMINDER-TOUCH 的两项验收：

1. 真实触达：桌面渠道按平台/开关装配；提醒通知投递到全部已启用渠道（inapp +
   desktop）；系统 Toast 失败如实报错，不把「脚本没跑成」写成已送达。
2. 会话留痕：`reminder_create` 记录发起会话 → 触发时 `ReminderNotice.session_id`
   带到通知与注记 → 会话日志追加 `developer/message(source=reminder)`；API 宿主
   复用常驻 log，不产生重复 seq；会话不存在时安静跳过，不影响提醒投递。

全部使用 `FrozenClock`、假 `show_fn` 与脚本化假模型，不弹真实系统通知、不访问网络。
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.runtime_events import NoticeRaised
from universal_agent.bootstrap.application import Runtime
from universal_agent.bootstrap.notification_wiring import build_notification_service
from universal_agent.bootstrap.reminder_trace import REMINDER_NOTE_SOURCE
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.clock import FrozenClock
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.model.types import ToolCallBlock
from universal_agent.notification.channels import (
    DesktopChannel,
    build_desktop_channel,
    desktop_notify_enabled,
    show_windows_toast,
)
from universal_agent.notification.contracts import DeliveryState, NoticeType
from universal_agent.notification.service import DeliveryOutcome
from universal_agent.scheduler.contracts import ReminderNotice
from universal_agent.scheduler.reminders import (
    EVENT_NOTICE,
    ReminderScheduler,
    ReminderStore,
)
from universal_agent.scheduler.tools import build_reminder_tools
from universal_agent.security.permission import PermissionMode, Policy
from universal_agent.session.events import SessionEventType
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import ToolRegistry
from universal_agent.tool.types import ToolContext

START = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)
SELECTION = ModelSelection(provider="fake", model="m")


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        llm_trace_enabled=False,
    )


async def _runtime(tmp_path: Path, *, clock: FrozenClock, script: list[Any] | None = None):
    registry = LlmRegistry()
    registry.register(FakeLlm(script or []), name="fake", make_default=SELECTION)
    return await Runtime.create(_settings(tmp_path), llm=registry, clock=clock)


def _notice(
    *,
    text: str = "该吃饭了",
    reminder_id: str = "r1",
    fire_count: int = 1,
    session_id: str | None = None,
) -> ReminderNotice:
    now = datetime.now(UTC)
    return ReminderNotice(
        text=text,
        reminder_id=reminder_id,
        fire_count=fire_count,
        scheduled_for=now,
        fired_at=now,
        trigger_id=f"trig-{reminder_id}-{fire_count}",
        session_id=session_id,
    )


# —— 1. 桌面渠道装配：只在 Windows 且开关打开时注册 ——


def test_build_desktop_channel_requires_enabled_and_win32() -> None:
    async def fake_show(title: str, content: str) -> DeliveryOutcome:
        return DeliveryOutcome(accepted=True, confirmed=False, detail="fake")

    assert build_desktop_channel(enabled=False, platform="win32") is None
    assert build_desktop_channel(enabled=True, platform="linux") is None
    channel = build_desktop_channel(enabled=True, platform="win32", show_fn=fake_show)
    assert isinstance(channel, DesktopChannel)
    assert channel.name == "desktop"
    assert channel.headless is False
    assert channel.supports_confirmation() is False


def test_desktop_notify_enabled_env_parsing() -> None:
    assert desktop_notify_enabled({}) is True
    assert desktop_notify_enabled({"UA_OS_NOTIFY": ""}) is True
    assert desktop_notify_enabled({"UA_OS_NOTIFY": "1"}) is True
    assert desktop_notify_enabled({"UA_OS_NOTIFY": "yes"}) is True
    for raw in ("0", "false", "FALSE", "off", "No", " 0 "):
        assert desktop_notify_enabled({"UA_OS_NOTIFY": raw}) is False, raw


async def test_show_windows_toast_fails_honestly_off_windows(monkeypatch: Any) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    outcome = await show_windows_toast("定时提醒", "该吃饭了")
    assert outcome.accepted is False
    assert outcome.confirmed is False
    assert "win32" in (outcome.error or "")


# —— 2. 通知桥接：提醒走全部启用渠道并带 session_id；非提醒仍只走 inapp ——


async def test_reminder_bridge_routes_desktop_and_keeps_session_id(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []

    async def fake_show(title: str, content: str) -> DeliveryOutcome:
        calls.append((title, content))
        return DeliveryOutcome(accepted=True, confirmed=False, detail="fake toast")

    desktop = build_desktop_channel(enabled=True, platform="win32", show_fn=fake_show)
    assert desktop is not None
    bus = TypedEventBus()
    svc = build_notification_service(tmp_path, bus, extra_channels=[desktop])

    await bus.emit(EVENT_NOTICE, _notice(text="该吃饭了", session_id="sess-1"))

    notes = [n for n in svc.list_notifications() if n.type is NoticeType.REMINDER_DUE]
    assert len(notes) == 1
    note = notes[0]
    assert note.body == "该吃饭了"
    assert note.session_id == "sess-1"
    assert set(note.channels) == {"inapp", "desktop"}
    # 桌面渠道真的被调用，且拿到的是渲染后的正文（标题 + 正文）。
    assert calls == [("定时提醒", "定时提醒\n该吃饭了")]
    assert not any(a.state is DeliveryState.FAILED for a in note.attempts)


async def test_http_created_reminder_without_session_still_delivered(tmp_path: Path) -> None:
    """HTTP / 旧数据创建的提醒没有 session_id：照常投递，通知的 session_id 为空。"""

    async def fake_show(title: str, content: str) -> DeliveryOutcome:
        return DeliveryOutcome(accepted=True, confirmed=False, detail="fake toast")

    desktop = build_desktop_channel(enabled=True, platform="win32", show_fn=fake_show)
    assert desktop is not None
    bus = TypedEventBus()
    svc = build_notification_service(tmp_path, bus, extra_channels=[desktop])

    await bus.emit(EVENT_NOTICE, _notice(reminder_id="r-http", session_id=None))

    notes = [n for n in svc.list_notifications() if n.type is NoticeType.REMINDER_DUE]
    assert len(notes) == 1
    assert notes[0].session_id is None
    assert set(notes[0].channels) == {"inapp", "desktop"}


async def test_non_reminder_notice_keeps_inapp_only(tmp_path: Path) -> None:
    """审批/命令等其它通知不因注册了桌面渠道而被顺带弹窗。"""
    calls: list[tuple[str, str]] = []

    async def fake_show(title: str, content: str) -> DeliveryOutcome:
        calls.append((title, content))
        return DeliveryOutcome(accepted=True, confirmed=False, detail="fake toast")

    desktop = build_desktop_channel(enabled=True, platform="win32", show_fn=fake_show)
    assert desktop is not None
    bus = TypedEventBus()
    svc = build_notification_service(tmp_path, bus, extra_channels=[desktop])

    await bus.emit(EVENT_NOTICE, NoticeRaised(text="命令输出一行", source="command"))

    notes = svc.list_notifications()
    assert len(notes) == 1
    assert notes[0].channels == ["inapp"]
    assert notes[0].session_id is None
    assert calls == []


async def test_stale_desktop_config_is_not_a_target_when_unregistered(tmp_path: Path) -> None:
    """曾启用桌面渠道、本次启动未注册（UA_OS_NOTIFY=0 / 非 Windows）时，不再列为投递目标。"""

    async def fake_show(title: str, content: str) -> DeliveryOutcome:
        return DeliveryOutcome(accepted=True, confirmed=False, detail="fake toast")

    desktop = build_desktop_channel(enabled=True, platform="win32", show_fn=fake_show)
    assert desktop is not None
    bus1 = TypedEventBus()
    svc1 = build_notification_service(tmp_path, bus1, extra_channels=[desktop])
    await bus1.emit(EVENT_NOTICE, _notice(reminder_id="r-desktop"))
    first = svc1.list_notifications()[-1]
    assert set(first.channels) == {"inapp", "desktop"}

    # 同一 data_dir 二次启动：本次不注册 desktop，但 channels.json 里还留着旧的
    # desktop enabled=true 配置（桌面渠道注册过就会持久化）。它不能被当成投递目标。
    bus2 = TypedEventBus()
    svc2 = build_notification_service(tmp_path, bus2, extra_channels=None)
    assert any(c.name == "desktop" and c.enabled for c in svc2.list_channels())
    await bus2.emit(EVENT_NOTICE, _notice(reminder_id="r-no-desktop"))

    second = svc2.list_notifications()[-1]
    assert second.body == "该吃饭了"
    assert second.channels == ["inapp"]
    assert [a.channel for a in second.attempts] == ["inapp"]
    assert not any(a.state is DeliveryState.FAILED for a in second.attempts)


# —— 3. 工具路径：发起会话落进 reminder payload，触发时带回 notice ——


async def test_reminder_tool_records_session_and_notice_carries_it(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    bus = TypedEventBus()
    store = ReminderStore(tmp_path / "reminders.json", clock=clock)
    scheduler = ReminderScheduler(store, bus, clock=clock, interval_s=9999)
    registry = ToolRegistry()
    registry.extend(build_reminder_tools(scheduler))
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), bus=bus)
    ctx = ToolContext(session_id="s1", turn=1, step=1, services={"reminders": scheduler})

    call = ToolCallBlock(
        id="c1",
        name="reminder_create",
        arguments={"text": "吃饭", "due_at": "2026-12-12T08:01:00+00:00"},
    )
    run = await executor.run(call, ctx)
    assert run.outcome.is_error is False, run.outcome.content

    created = store.all()[0]
    assert created.session_id == "s1"
    # 统一调度存储里也带着来源会话（重启/迁移后不丢）。
    schedules_doc = json.loads(
        (tmp_path / "scheduler" / "schedules.json").read_text(encoding="utf-8")
    )
    items = schedules_doc if isinstance(schedules_doc, list) else schedules_doc["schedules"]
    payloads = [item.get("payload", {}) for item in items if isinstance(item, dict)]
    assert any(p.get("session_id") == "s1" for p in payloads)
    # 兼容投影重读仍带 session_id。
    assert ReminderStore(tmp_path / "reminders.json", clock=clock).all()[0].session_id == "s1"

    notices: list[ReminderNotice] = []

    async def collect(payload: object) -> None:
        if isinstance(payload, ReminderNotice):
            notices.append(payload)

    bus.on(EVENT_NOTICE, collect)
    clock.advance(60)
    assert await scheduler.tick() == 1
    assert len(notices) == 1
    assert notices[0].text == "吃饭"
    assert notices[0].session_id == "s1"


async def test_reminder_without_session_yields_notice_without_session(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    bus = TypedEventBus()
    store = ReminderStore(tmp_path / "reminders.json", clock=clock)
    scheduler = ReminderScheduler(store, bus, clock=clock, interval_s=9999)
    store.create("喝水", due_at=START + timedelta(minutes=1))

    notices: list[ReminderNotice] = []

    async def collect(payload: object) -> None:
        if isinstance(payload, ReminderNotice):
            notices.append(payload)

    bus.on(EVENT_NOTICE, collect)
    clock.advance(60)
    assert await scheduler.tick() == 1
    assert len(notices) == 1
    assert notices[0].session_id is None


# —— 4. 运行时：触发后把注记写回发起会话，并照常落通知 ——


async def test_runtime_reminder_trace_appends_developer_message(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    rt = await _runtime(tmp_path, clock=clock)
    try:
        log = await rt.new_session(title="提醒留痕")
        sid = str(log.session_id)
        rt.reminders.store.create("吃饭", due_at=START + timedelta(seconds=5), session_id=sid)

        clock.advance(5)
        assert await rt.reminders.tick() == 1

        events = await rt.store.load(sid)
        dev = [e for e in events if e.type is SessionEventType.DEVELOPER_MESSAGE]
        assert len(dev) == 1
        assert dev[0].data.get("source") == REMINDER_NOTE_SOURCE
        text = getattr(dev[0].message(), "text", "")
        assert "定时提醒已触发：吃饭" in text
        # 追加注记没有破坏事件流序号。
        assert [e.seq for e in events] == list(range(len(events)))

        notes = [
            n for n in rt.notifications.list_notifications() if n.type is NoticeType.REMINDER_DUE
        ]
        assert len(notes) == 1
        assert notes[0].session_id == sid
        assert notes[0].channels == ["inapp"]
        assert notes[0].event_id is not None
    finally:
        await rt.close()


async def test_runtime_reminder_without_session_writes_no_note(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    rt = await _runtime(tmp_path, clock=clock)
    try:
        other = await rt.new_session(title="无关会话")
        other_sid = str(other.session_id)
        rt.reminders.store.create("无来源提醒", due_at=START + timedelta(seconds=5))

        clock.advance(5)
        assert await rt.reminders.tick() == 1

        events = await rt.store.load(other_sid)
        assert not [e for e in events if e.type is SessionEventType.DEVELOPER_MESSAGE]
    finally:
        await rt.close()


async def test_note_session_missing_or_deleted_session_returns_false(tmp_path: Path) -> None:
    rt = await _runtime(tmp_path, clock=FrozenClock(START))
    try:
        assert await rt.note_session("session-does-not-exist", "定时提醒已触发：x") is False
    finally:
        await rt.close()


async def test_note_session_uses_api_hook_when_present(tmp_path: Path) -> None:
    """`session_noter` 钩子存在时由宿主独占写入，Runtime 不再自行加载日志。"""
    rt = await _runtime(tmp_path, clock=FrozenClock(START))
    seen: list[tuple[str, str, str]] = []
    try:
        log = await rt.new_session(title="hook")
        sid = str(log.session_id)

        async def hook(session_id: str, text: str, source: str) -> bool:
            seen.append((session_id, text, source))
            return True

        rt.session_noter = hook
        assert await rt.note_session(sid, "注记", source="reminder") is True
        assert seen == [(sid, "注记", "reminder")]
        events = await rt.store.load(sid)
        assert not [e for e in events if e.type is SessionEventType.DEVELOPER_MESSAGE]
    finally:
        await rt.close()


# —— 5. API 宿主：复用常驻 log 写注记，不出现重复 seq ——


def test_api_host_reminder_note_uses_resident_log_without_duplicate_seq(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    settings = _settings(tmp_path)
    registry = LlmRegistry()
    llm = FakeLlm([text_stream("收到"), text_stream("好")])
    registry.register(llm, name="fake", make_default=SELECTION)
    rt = asyncio.run(Runtime.create(settings, llm=registry, clock=clock))
    app = create_app(settings, runtime=rt)

    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            assert rt.session_noter is not None
            sid = client.post("/sessions", json={"title": "api-remind"}).json()["session_id"]

            # 先跑一轮，让会话进入常驻 Agent 缓存（(log, agent) 一起缓存）。
            r1 = client.post(f"/sessions/{sid}/messages", json={"text": "你好"})
            assert r1.status_code == 200, r1.text

            # 提醒到点：注记必须写进缓存的那份 log（不是另开一份旧 seq 续写）。
            asyncio.run(
                rt.notice_bus.emit(
                    EVENT_NOTICE,
                    _notice(text="吃饭", reminder_id="r-api", session_id=sid),
                )
            )

            # 不存在的会话：安静跳过，不抛错、不影响通知落盘。
            asyncio.run(
                rt.notice_bus.emit(
                    EVENT_NOTICE,
                    _notice(text="孤儿", reminder_id="r-orphan", session_id="missing-sid"),
                )
            )

            # 注记之后会话仍可正常继续下一轮。
            r2 = client.post(f"/sessions/{sid}/messages", json={"text": "继续"})
            assert r2.status_code == 200, r2.text

            events = asyncio.run(rt.store.load(sid))
            dev = [e for e in events if e.type is SessionEventType.DEVELOPER_MESSAGE]
            assert len(dev) == 1
            assert dev[0].data.get("source") == REMINDER_NOTE_SOURCE
            assert "定时提醒已触发：吃饭" in getattr(dev[0].message(), "text", "")
            seqs = [e.seq for e in events]
            assert seqs == list(range(len(events)))

            # /stream 的事件回放白名单包含 developer/message：刷新页面能看到注记。
            replay = client.get(f"/sessions/{sid}/events", params={"after_seq": -1}).json()
            assert "developer/message" in [e["type"] for e in replay["events"]]

            notes = [
                n
                for n in rt.notifications.list_notifications()
                if n.type is NoticeType.REMINDER_DUE
            ]
            assert {n.session_id for n in notes} == {sid, "missing-sid"}
    finally:
        asyncio.run(rt.close())
