"""P2-1：Runtime 装配的 SCHEDULE 消费者与计时器到点唤醒。"""

from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.bootstrap import runtime_support
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.experience.watch import ExperienceWatcher
from universal_agent.interfaces.api.app import create_app
from universal_agent.kernel.clock import FrozenClock
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.scheduler.contracts import (
    ScheduleKind,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleType,
    TriggerReason,
    TriggerRecord,
    TriggerStatus,
    build_trigger_record,
)
from universal_agent.security.contracts import GrantScope, GrantStatus
from universal_agent.security.permission import ApprovalRequest, DangerLevel, PermissionMode
from universal_agent.session.events import SessionEventType
from universal_agent.tool.execution import local
from universal_agent.tool.execution.changes import FAILED

START = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)


@pytest.fixture
def local_file_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """仅模拟 Windows 本机定时写能力；实际写入仍限各个测试的临时根。"""
    monkeypatch.setattr(runtime_support, "_SCHEDULED_LOCAL_WRITES", True)


async def _runtime(
    tmp_path: Path, clock: FrozenClock, script: list[Any] | None = None, *, extract: str = "off"
) -> Runtime:
    data = tmp_path / ".ua"
    settings = Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
        experience_extract=extract,
        remember_approvals=True,
        full_auto_no_ask=True,
        task_driver_allow_unattended_exec=True,
        scheduler_poll_s=9999.0,
        scheduler_max_history=50,
        scheduler_max_pending=10,
    )
    registry = LlmRegistry()
    fake = FakeLlm(script or [])
    registry.register(fake, name="fake", make_default=ModelSelection(provider="fake", model="m"))
    # 常驻 poll_loop 在遇到 FrozenClock 时会自行推进全局时间。只暴露 Clock 的两个
    # 读取方法，仍由用例显式 advance，避免后台轮询越过认领、等批或提交的时间屏障。
    time_source = SimpleNamespace(now=clock.now, monotonic=clock.monotonic)
    return await Runtime.create(settings, llm=registry, clock=time_source)


async def _settled(runtime: Runtime) -> list[TriggerRecord]:
    assert runtime.scheduler is not None
    async with asyncio.timeout(3):
        while True:
            records = runtime.scheduler.list_triggers(kind=ScheduleKind.SCHEDULE)
            if records and all(
                item.status is not TriggerStatus.PENDING
                and not runtime.scheduler.prompt_running(item)
                for item in records
            ):
                return records
            await asyncio.sleep(0.01)


async def test_schedule_trigger_queues_prompt_and_honors_max_runs(tmp_path: Path) -> None:
    clock = FrozenClock(start=START)
    runtime = await _runtime(tmp_path, clock)
    assert runtime.scheduler is not None
    log = await runtime.new_session(title="schedule-target")
    delivered: list[tuple[str, str, str | None, bool]] = []

    started, release = asyncio.Event(), asyncio.Event()

    async def fake_prompt(trigger: TriggerRecord) -> tuple[TriggerStatus, str]:
        assert trigger.claimed_at == clock.now()
        assert trigger.schedule_id == schedule.id
        data = trigger.payload
        delivered.append((data["name"], data["prompt"], data["session_id"], data["new_session"]))
        started.set()
        await release.wait()
        return TriggerStatus.PROCESSED, "turn_completed"

    runtime._run_scheduled_prompt = fake_prompt  # type: ignore[method-assign]
    schedule = runtime.scheduler.create_schedule(
        kind=ScheduleKind.SCHEDULE,
        timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START + timedelta(minutes=1)),
        timezone="UTC",
        payload={
            "name": "早报",
            "prompt": "生成早报",
            "session_id": str(log.session_id),
            "created_by": str(log.session_id),
            "execution_root": str(tmp_path),
            "new_session": False,
            "max_runs": 1,
        },
    )
    await runtime.lifecycle.start()
    clock.advance(60)
    await runtime.reminders.tick()
    await asyncio.wait_for(started.wait(), 3)
    assert await runtime.scheduler.tick() == 0
    (pending,) = runtime.scheduler.list_triggers(kind=ScheduleKind.SCHEDULE)
    assert pending.status is TriggerStatus.PENDING
    assert runtime.scheduler.prompt_current(pending)
    assert runtime.scheduler.prompt_running(pending)
    release.set()
    triggers = await _settled(runtime)
    assert len(triggers) == 1
    assert triggers[0].status is TriggerStatus.PROCESSED
    assert triggers[0].detail == "turn_completed"
    assert triggers[0].id == pending.id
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

    triggers = await _settled(runtime)
    assert len(triggers) == 1
    assert triggers[0].status is TriggerStatus.FAILED
    assert triggers[0].detail == "missing_prompt"
    await runtime.close()


@pytest.mark.parametrize(
    ("receipt", "status", "detail"),
    [
        ({"ok": True, "reason": "completed"}, TriggerStatus.PROCESSED, "turn_completed"),
        ({"ok": True, "reason": "blocked"}, TriggerStatus.FAILED, "turn_blocked"),
        ({"ok": True, "reason": "interrupted"}, TriggerStatus.CANCELLED, "turn_interrupted"),
        ({"ok": False, "error": "busy"}, TriggerStatus.FAILED, "busy"),
        ({"ok": False, "error": "private body"}, TriggerStatus.FAILED, "delivery_unconfirmed"),
    ],
)
async def test_prompt_uses_origin_and_actual_sender_receipt(
    tmp_path: Path, receipt: dict[str, Any], status: TriggerStatus, detail: str
) -> None:
    clock = FrozenClock(start=START)
    runtime = await _runtime(tmp_path, clock)
    assert runtime.scheduler is not None
    source = str((await runtime.new_session(title="origin", bind_owner=True)).session_id)
    target = str((await runtime.new_session(title="destination", bind_owner=True)).session_id)
    assert source != target
    calls: list[tuple[str, str, str]] = []
    notes: list[str] = []

    async def sender(sid: str, text: str, origin: str, bound: TriggerRecord) -> dict[str, Any]:
        assert runtime.scheduler.prompt_current(bound)
        assert bound.delivery_session_id == target and bound.claimed_at == START
        assert runtime.scheduler.bind_prompt_target(bound, origin) is None
        calls.append((sid, text, origin))
        return {**receipt, "session_id": sid}

    async def note(sid: str, text: str, *, source: str) -> bool:
        notes.append(text)
        return True

    runtime.scheduled_sender = sender
    runtime.note_session = note  # type: ignore[method-assign]
    runtime.scheduler.create_schedule(
        kind=ScheduleKind.SCHEDULE,
        timing=ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=START),
        payload={
            "name": "日报",
            "prompt": "生成日报",
            "created_by": source,
            "session_id": target,
            "new_session": False,
            "execution_root": str(tmp_path),
        },
    )
    try:
        assert await runtime.scheduler.tick() == 1
        (item,) = await _settled(runtime)
        assert item.status is status and item.detail == detail and item.claimed_at == START
        assert item.delivery_session_id == target
        assert await runtime.scheduler.tick() == 0
        assert calls == [(target, "生成日报", source)] and notes == []
    finally:
        await runtime.close()


@asynccontextmanager
async def _api(tmp_path: Path, clock: FrozenClock, script: list[Any], *, extract: str = "off"):
    rt = await _runtime(tmp_path, clock, script, extract=extract)
    app = create_app(rt.settings, runtime=rt)
    async with app.router.lifespan_context(app):
        assert rt.scheduler and rt.reminders
        await rt.reminders.stop()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/schedules")).status_code == 403
            paired = await client.get(
                "/api/admin/session", headers={"x-ua-control-token": app.state.admin_token}
            )
            assert paired.status_code == 200
            sid = (await client.post("/sessions", json={"title": "定时执行"})).json()["session_id"]
            yield client, rt, sid


def _plan(rt: Runtime, sid: str, **overrides: Any):
    assert rt.scheduler
    return rt.scheduler.create_schedule(
        kind=ScheduleKind.SCHEDULE,
        timing=ScheduleTiming(
            type=ScheduleType.FIXED_INTERVAL, first_fire_at=START, interval_seconds=60
        ),
        payload={
            "created_by": sid,
            "session_id": sid,
            "new_session": False,
            "name": "日报",
            "prompt": "写日报",
            "execution_root": str(rt.execution.workspace.root),
            **overrides,
        },
    )


@pytest.mark.usefixtures("local_file_host")
async def test_scheduled_writer_requires_new_approval_for_each_fire_and_rebinds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FrozenClock(START)
    observed: list[tuple[ExperienceWatcher, int]] = []

    def watch(self: ExperienceWatcher, *, turn: int, events: Any) -> None:
        observed.append((self, turn))

    monkeypatch.setattr(ExperienceWatcher, "after_turn", watch)
    args = {"path": "report.txt", "content": "only once"}
    write = ("call-same", "write_file", args)
    script = [
        text_stream("前台"),
        tool_stream([write]),
        text_stream("已拒绝"),
        tool_stream([write]),
        text_stream("已写"),
        tool_stream(
            [("foreground", "write_file", {"path": "foreground.txt", "content": "returned"})]
        ),
        text_stream("回前台"),
    ]
    async with _api(tmp_path, clock, script, extract="allow") as (client, rt, sid):
        messages = f"/sessions/{sid}/messages"
        assert (await client.post(messages, json={"text": "预热"})).status_code == 200
        [(watcher, first)] = observed
        plan = _plan(rt, sid)
        path = tmp_path / "report.txt"
        seen = set()
        for approve in (False, True):
            assert await rt.scheduler.tick() == 1
            [record] = await rt.approvals.wait_for_pending()
            assert record.tool_call_id == "call-same" and record.must_confirm
            assert record.schedule_trigger_id and record.schedule_trigger_id not in seen
            seen.add(record.schedule_trigger_id)
            assert record.source_session_id == sid and record.execution_root == str(tmp_path)
            assert rt.session_locks[sid].locked() and not path.exists()
            latest = (await client.get(f"/schedules/{plan.id}")).json()["schedule"]["last_trigger"]
            assert (
                latest["id"] == record.schedule_trigger_id
                and latest["delivery"] == "waiting_approval"
            )
            [product] = (await client.get("/authz/approvals?product=true")).json()
            assert product["approval_id"] == product["id"] == record.id
            assert product["schedule_trigger_id"] == latest["id"] and not product["rememberable"]
            body = {"approved": approve, "version": record.version}
            url = f"/authz/approvals/{record.id}/decide"
            assert (
                await client.post(f"/sessions/{sid}/approvals/call-same", json=body)
            ).status_code == 409
            assert (await client.post(url, json={**body, "scope": "task"})).status_code == 409
            assert (await client.post(url, json=body)).status_code == 200
            assert (await client.post(url, json=body)).status_code == 409
            await _settled(rt)
            row = rt.scheduler.get_trigger(record.schedule_trigger_id)
            assert row.status is (TriggerStatus.PROCESSED if approve else TriggerStatus.FAILED)
            assert row.detail == ("turn_completed" if approve else "turn_tools_failed")
            assert path.exists() is approve
            assert observed == [(watcher, first)]
            assert not rt.authorization.list_tokens() and not rt.authorization.pending_resumes()
            clock.advance(60)
        assert path.read_text(encoding="utf-8") == "only once"
        assert (await client.post(messages, json={"text": "继续"})).status_code == 200
        assert (tmp_path / "foreground.txt").read_text(encoding="utf-8") == "returned"
        assert observed == [(watcher, first), (watcher, first + 3)]
        assert not rt.approvals.pending()
        log = await rt.open_session(sid)
        starts = [e.data for e in log.events if e.type is SessionEventType.TURN_START]
        assert [s["trigger"] for s in starts] == ["user", "external", "external", "user"]
        assert all("task_id" not in s for s in starts)
        assert len({e.seq for e in log.events}) == len(log.events)
        foreground = asyncio.create_task(
            rt.approvals.approve(
                ApprovalRequest(
                    session_id=sid,
                    tool_call_id="call-same",
                    tool="write_file",
                    danger=DangerLevel.WRITE,
                    reason="new foreground",
                    arguments=args,
                )
            )
        )
        try:
            [pending] = await rt.approvals.wait_for_pending()
            assert not pending.schedule_trigger_id
            assert (
                await client.post(f"/sessions/{sid}/approvals/call-same", json={"approved": True})
            ).status_code == 409
            assert not foreground.done()
            assert await rt.approvals.resolve(pending.id, approved=False, actor="user")
            assert not (await foreground).approved
        finally:
            foreground.cancel()
            await asyncio.gather(foreground, return_exceptions=True)


async def test_schedule_duplicate_call_in_one_step_cannot_hide_failure(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    script = [
        tool_stream([("duplicate", "read_file", {}), ("duplicate", "list_dir", {})]),
        text_stream("结束"),
    ]
    async with _api(tmp_path, clock, script) as (_, rt, sid):
        _plan(rt, sid)
        assert await rt.scheduler.tick() == 1
        [row] = await _settled(rt)
        log = await rt.open_session(sid)
        calls = [e for e in log.events if e.type is SessionEventType.TOOL_CALL]
        assert [e.tool_call_id() for e in calls] == ["duplicate", "duplicate"]
        assert calls[0].data["step"] == calls[1].data["step"]
        assert row.status is TriggerStatus.FAILED and row.detail == "turn_tools_failed"


@pytest.mark.usefixtures("local_file_host")
@pytest.mark.parametrize("stop", ["cancel", "turn", "revoke", "revoke_second"])
async def test_schedule_stopped_waiter_refuses_late_approval_and_unlocks(
    tmp_path: Path, stop: str
) -> None:
    clock = FrozenClock(START)
    script = [
        tool_stream([("wait", "write_file", {"path": "blocked.txt", "content": "never"})]),
        text_stream("结束"),
    ]
    async with _api(tmp_path, clock, script) as (client, rt, sid):
        target = str((await rt.new_session(bind_owner=True)).session_id)
        for key in ("single", "second"):
            await rt.authorization.create_grant(
                key, scope=GrantScope.LIMITED, tools=("write_file",), session_id=target, max_uses=1
            )
        _plan(rt, sid, session_id=target)
        assert await rt.scheduler.tick() == 1
        [approval] = await rt.approvals.wait_for_pending()
        assert approval.grant_id == "single" and approval.session_id == target
        assert all(rt.session_locks[key].locked() for key in (sid, target))
        if stop.startswith("revoke"):
            await rt.authorization.set_grant_status(
                "second" if stop == "revoke_second" else "single", GrantStatus.REVOKED, actor="user"
            )
        else:
            url = f"/sessions/{target}/cancel"
            result = (
                await client.post(url)
                if stop == "cancel"
                else await client.post(url, json={"scope": "turn"})
            )
            assert result.status_code == 200 and result.json()["cancelled"]
        late = await client.post(
            f"/authz/approvals/{approval.id}/decide",
            json={"approved": True, "version": approval.version},
        )
        assert late.status_code == 409
        [settled] = await _settled(rt)
        assert settled.status in (TriggerStatus.CANCELLED, TriggerStatus.FAILED)
        assert all(not rt.session_locks[key].locked() for key in (sid, target))
        assert not (tmp_path / "blocked.txt").exists() and not rt.approvals.pending()
        assert not rt.authorization.list_tokens() and not rt.authorization.pending_resumes()
        assert all(rt.authorization.get_grant(key).used == 0 for key in ("single", "second"))


@pytest.mark.usefixtures("local_file_host")
async def test_schedule_last_grant_is_still_once_and_not_available_to_next_run(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(START)
    script = [
        tool_stream([("once", "write_file", {"path": "last.txt", "content": "one"})]),
        text_stream("结束"),
    ]
    async with _api(tmp_path, clock, script) as (client, rt, sid):
        await rt.authorization.create_grant(
            "single", scope=GrantScope.LIMITED, tools=("write_file",), session_id=sid, max_uses=1
        )
        _plan(rt, sid)
        assert await rt.scheduler.tick() == 1
        [approval] = await rt.approvals.wait_for_pending()
        assert approval.grant_id == "single" and approval.must_confirm
        assert rt.authorization.get_grant("single").used == 0
        assert (
            await client.post(
                f"/authz/approvals/{approval.id}/decide",
                json={"approved": True, "version": approval.version},
            )
        ).status_code == 200
        [settled] = await _settled(rt)
        assert (
            settled.detail == "turn_completed"
            and (tmp_path / "last.txt").read_text(encoding="utf-8") == "one"
        )
        grant = rt.authorization.get_grant("single")
        assert grant.used == 1 and grant.status is GrantStatus.EXHAUSTED
        assert rt.authorization.tool_execution_block_reason(sid)
        clock.advance(60)
        assert await rt.scheduler.tick() == 1
        rows = await _settled(rt)
        assert len(rows) == 2 and sum(row.status is TriggerStatus.FAILED for row in rows) == 1
        [denied] = [row for row in rows if row.id != settled.id]
        assert denied.status is TriggerStatus.FAILED and denied.detail == "workspace_mismatch"
        assert denied.delivery_session_id is None
        log = await rt.open_session(sid)
        assert sum(e.type is SessionEventType.TURN_START for e in log.events) == 1
        assert not rt.approvals.pending() and not rt.authorization.pending_resumes()


@pytest.mark.usefixtures("local_file_host")
async def test_pause_invalidates_waiter_and_new_target_is_not_recreated(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    script = [
        tool_stream([("c1", "write_file", {"path": "blocked.txt", "content": "never"})]),
        text_stream("结束"),
    ]
    async with _api(tmp_path, clock, script) as (client, rt, sid):
        plan = _plan(rt, sid, new_session=True)
        assert await rt.scheduler.tick() == 1
        [approval] = await rt.approvals.wait_for_pending()
        [pending] = rt.scheduler.list_triggers(kind=ScheduleKind.SCHEDULE)
        assert pending.delivery_session_id == approval.session_id != sid
        assert approval.source_session_id == sid and approval.schedule_trigger_id == pending.id
        assert (await client.post(f"/schedules/{plan.id}/pause")).status_code == 200
        response = await client.post(
            f"/authz/approvals/{approval.id}/decide",
            json={"approved": True, "version": approval.version},
        )
        assert response.status_code == 409
        [settled] = await _settled(rt)
        assert settled.status is TriggerStatus.FAILED and not (tmp_path / "blocked.txt").exists()
        assert not rt.authorization.pending_resumes() and not rt.approvals.pending()
        assert not rt.authorization.list_tokens()
        sessions = {m.session_id for m in await rt.store.list_meta()}
        assert sessions == {sid, approval.session_id}
    restarted = await _runtime(tmp_path, clock)
    try:
        assert restarted.scheduler and await restarted.scheduler.tick() == 0
        assert restarted.scheduler.get_trigger(pending.id) == settled
        assert {m.session_id for m in await restarted.store.list_meta()} == sessions
        assert (
            not restarted.authorization.pending_resumes()
            and not (tmp_path / "blocked.txt").exists()
        )
    finally:
        await restarted.close()


@pytest.mark.usefixtures("local_file_host")
@pytest.mark.parametrize(
    "tool, stop",
    [
        ("write_file", "pause"),
        ("edit_file", "revoke"),
        ("edit_file", "expire"),
        ("edit_file", "expire_at_resolve"),
        ("write_file", "deny"),
        ("edit_file", "new_constraint"),
        ("write_file", "first_constraint"),
    ],
)
async def test_scheduled_approved_file_rechecks_after_prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, stop: str
) -> None:
    clock = FrozenClock(START)
    target = tmp_path / "guarded.txt"
    script: list[Any] = []
    if tool == "edit_file":
        target.write_bytes(b"before")
        script.append(tool_stream([("inspect", "read_file", {"path": target.name})]))
        args = {"path": target.name, "old_string": "before", "new_string": "after"}
    else:
        args = {"path": target.name, "content": "after"}
    script.extend([tool_stream([("replace", tool, args)]), text_stream("已结束")])
    loop = asyncio.get_running_loop()
    ready, release = asyncio.Event(), threading.Event()
    prepare = local.prepare_atomic_write
    prepared: list[Path] = []

    def hold(path: Path, data: bytes) -> Path:
        tmp = prepare(path, data)
        if path == target:
            prepared.append(tmp)
            loop.call_soon_threadsafe(ready.set)
            if not release.wait(8):
                raise TimeoutError("prepare barrier not released")
        return tmp

    monkeypatch.setattr(local, "prepare_atomic_write", hold)
    async with _api(tmp_path, clock, script) as (client, rt, sid):
        keys = () if stop == "first_constraint" else ("quota", "constraint")
        for key in keys:
            await rt.authorization.create_grant(
                key,
                scope=GrantScope.LIMITED,
                session_id=sid,
                tools=(tool,),
                max_uses=1,
                expires_at=START + timedelta(seconds=5) if key == "constraint" else None,
            )
        plan = _plan(rt, sid)
        assert await rt.scheduler.tick() == 1
        [request] = await rt.approvals.wait_for_pending()
        assert request.tool == tool and request.must_confirm
        assert request.grant_id == ("quota" if keys else None)
        resolutions: list[Path] = []
        try:
            decided = await client.post(
                f"/authz/approvals/{request.id}/decide",
                json={"approved": True, "version": request.version},
            )
            assert decided.status_code == 200
            await asyncio.wait_for(ready.wait(), 3)
            assert clock.now() == START
            assert len(prepared) == 1 and prepared[0].read_bytes() == b"after"
            if stop == "pause":
                assert (await client.post(f"/schedules/{plan.id}/pause")).status_code == 200
            elif stop == "revoke":
                await rt.authorization.set_grant_status(
                    "constraint", GrantStatus.REVOKED, actor="user"
                )
            elif stop == "deny":
                await rt.authorization.add_deny_rule("write_*", actor="user")
            elif stop in ("first_constraint", "new_constraint"):
                await rt.authorization.create_grant(
                    "late",
                    scope=GrantScope.LIMITED,
                    session_id=sid,
                    tools=(tool,),
                    resources=("other.txt",),
                    max_uses=1,
                )
            elif stop == "expire_at_resolve":
                workspace = rt.execution.workspace
                resolve = workspace.resolve

                def slow_resolve(path: str) -> Path:
                    actual = resolve(path)
                    if actual == target and not resolutions:
                        resolutions.append(actual)
                        clock.advance(5)
                    return actual

                monkeypatch.setattr(workspace, "resolve", slow_resolve)
            else:
                clock.advance(5)
        finally:
            release.set()
        [row] = await _settled(rt)
        assert row.status is TriggerStatus.FAILED and row.id == request.schedule_trigger_id
        if stop == "expire_at_resolve":
            assert resolutions == [target]
        if stop in ("new_constraint", "first_constraint"):
            assert rt.authorization.get_grant("late").used == 0
        assert not prepared[0].exists()
        if tool == "edit_file":
            assert target.read_bytes() == b"before"
        else:
            assert not target.exists()
        [record] = rt.change_journal.list_records(session_id=sid, include_internal=True)
        assert (record.path, record.tool, record.status) == (target.name, tool, FAILED)
        assert not rt.change_journal.list_records(session_id=sid)
        assert not rt.approvals.pending() and not rt.authorization.list_tokens()
        assert not rt.authorization.pending_resumes() and not rt.session_locks[sid].locked()
        if stop != "first_constraint":
            assert all(rt.authorization.get_grant(key).used == 1 for key in ("quota", "constraint"))
    restarted = await _runtime(tmp_path, clock)
    try:
        assert restarted.scheduler and await restarted.scheduler.tick() == 0
        assert restarted.scheduler.get_trigger(row.id) == row
        assert restarted.change_journal.get(record.id).status == FAILED
        assert not restarted.authorization.pending_resumes()
    finally:
        await restarted.close()


@pytest.mark.parametrize("tool", ["write_file", "edit_file"])
async def test_scheduled_file_without_isolation_refuses_before_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    monkeypatch.setattr(runtime_support, "_SCHEDULED_LOCAL_WRITES", False)
    target = tmp_path / "host.txt"
    target.write_bytes(b"original")
    args = (
        {"path": target.name, "content": "new"}
        if tool == "write_file"
        else {"path": target.name, "old_string": "original", "new_string": "new"}
    )
    script = [tool_stream([("blocked", tool, args)]), text_stream("结束")]
    async with _api(tmp_path, FrozenClock(START), script) as (_, rt, sid):
        _plan(rt, sid)
        assert await rt.scheduler.tick() == 1
        [row] = await _settled(rt)
        assert row.status is TriggerStatus.FAILED and row.detail == "turn_tools_failed"
        log = await rt.open_session(sid)
        [result] = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
        assert "隔离任务副本" in str(result.data["message"])
        assert not rt.authorization.snapshot()["approvals"]
        assert not rt.change_journal.list_records(session_id=sid, include_internal=True)
        assert target.read_bytes() == b"original"


@pytest.mark.usefixtures("local_file_host")
async def test_paused_approval_releases_writers_without_any_decision(tmp_path: Path) -> None:
    script = [
        tool_stream([("wait", "write_file", {"path": "silent.txt", "content": "never"})]),
        text_stream("结束"),
    ]
    async with _api(tmp_path, FrozenClock(START), script) as (client, rt, sid):
        target = str((await rt.new_session(bind_owner=True)).session_id)
        plan = _plan(rt, sid, session_id=target)
        assert await rt.scheduler.tick() == 1
        [request] = await rt.approvals.wait_for_pending()
        assert (await client.post(f"/schedules/{plan.id}/pause")).status_code == 200
        [row] = await _settled(rt)
        assert row.id == request.schedule_trigger_id and row.status is TriggerStatus.FAILED
        assert not rt.approvals.pending() and not rt.authorization.pending_resumes()
        assert all(not rt.session_locks[key].locked() for key in (sid, target))
        assert not (tmp_path / "silent.txt").exists()


@pytest.mark.parametrize("name", ["shell", "exec_argv"])
async def test_scheduled_shell_timeout_closes_sandbox_handle_instead_of_creating_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    # 双入口都替换成句柄哨兵；不调用外部命令，不把此断言当作真实隔离验证。
    trace: list[Any] = []

    async def wait(*, timeout_s: float, cancel: Any) -> bool:
        trace.append(("wait", timeout_s))
        return False

    async def close() -> None:
        trace.append("closed")

    async def start(
        self: local.LocalExecution, command: Any, *, cwd: str | None, sandbox: bool
    ) -> Any:
        trace.append(("start", command, sandbox))
        return SimpleNamespace(wait=wait, close=close)

    monkeypatch.setattr(local.LocalExecution, "start", start)
    monkeypatch.setattr(local.LocalExecution, "start_argv", start)
    payload = {"command": "ua_sentinel"} if name == "shell" else {"argv": ["ua_sentinel"]}
    script = [tool_stream([("timeout", name, {**payload, "timeout_s": 0})]), text_stream("结束")]
    async with _api(tmp_path, FrozenClock(START), script) as (client, rt, sid):
        _plan(rt, sid)
        assert await rt.scheduler.tick() == 1
        [request] = await rt.approvals.wait_for_pending()
        assert request.tool == name and request.must_confirm and trace == []
        response = await client.post(
            f"/authz/approvals/{request.id}/decide",
            json={"approved": True, "version": request.version},
        )
        assert response.status_code == 200
        [row] = await _settled(rt)
        assert row.status is TriggerStatus.FAILED and row.detail == "turn_tools_failed"
        assert trace == [("start", next(iter(payload.values())), True), ("wait", 0), "closed"]
        log = await rt.open_session(sid)
        [result] = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
        assert "定时命令超时" in str(result.data["message"]) and not result.data.get("value")
        assert not rt.authorization.list_tokens() and not rt.authorization.pending_resumes()


@pytest.mark.parametrize("invalid", ["no_owner", "source_missing", "target_mismatch"])
async def test_schedule_requires_owner_and_both_exact_session_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    clock = FrozenClock(START)
    rt = await _runtime(tmp_path, clock)
    called = []

    async def sender(*args: Any) -> dict[str, Any]:
        called.append(args)
        return {"ok": True, "reason": "completed"}

    try:
        assert rt.scheduler
        rt.scheduled_sender = sender
        source = await rt.new_session(bind_owner=invalid != "no_owner")
        target = await rt.new_session()
        sid, tid = str(source.session_id), str(target.session_id)
        assert bool(rt.authorization.owner_id) is (invalid != "no_owner")
        read_meta = rt.store.read_meta

        async def read_at(key: Any):
            if invalid == "source_missing" and key == source.session_id:
                raise FileNotFoundError("source moved; stale list entry still exists")
            if invalid == "target_mismatch" and key == target.session_id:
                return source.meta
            return await read_meta(key)

        monkeypatch.setattr(rt.store, "read_meta", read_at)
        _plan(rt, sid, session_id=tid)
        if invalid != "target_mismatch":
            _plan(rt, sid, new_session=True)
        count = 1 if invalid == "target_mismatch" else 2
        assert await rt.scheduler.tick() == count
        rows = await _settled(rt)
        assert len(rows) == count and not called
        assert all(
            r.status is TriggerStatus.FAILED
            and r.detail == "workspace_mismatch"
            and r.delivery_session_id is None
            for r in rows
        )
        assert {m.session_id for m in await rt.store.list_meta()} == {sid, tid}
    finally:
        await rt.close()


async def test_no_host_or_stale_root_never_falls_back_or_creates_session(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    rt = await _runtime(tmp_path, clock)
    sid = str((await rt.new_session(bind_owner=True)).session_id)
    called = []

    async def sender(*args: Any) -> dict[str, Any]:
        called.append(args)
        return {"ok": True, "reason": "completed"}

    try:
        assert rt.scheduler
        rt.session_sender = sender
        _plan(rt, sid, new_session=True)
        assert await rt.scheduler.tick() == 1
        [row] = await _settled(rt)
        assert row.detail == "no_scheduled_host"
        rt.scheduled_sender = sender
        old = _plan(rt, sid, execution_root=None, new_session=True)
        _plan(rt, sid, execution_root=str(tmp_path / "different"), new_session=True)
        # 两份新定义只有一份能推进。即使误交给消费者也会拒绝缺根输入。
        assert await rt.scheduler.tick() == 1
        orphan = build_trigger_record(
            old, scheduled_for=START, fired_at=START, reason=TriggerReason.SCHEDULED, fire_count=1
        )
        status, detail = await rt._run_scheduled_prompt(orphan)
        assert status is TriggerStatus.FAILED and detail == "unbound_workspace"
        records = await _settled(rt)
        assert len(records) == 2
        assert {r.detail for r in records} | {detail} == {
            "no_scheduled_host",
            "unbound_workspace",
            "workspace_mismatch",
        }
        assert not called and [m.session_id for m in await rt.store.list_meta()] == [sid]
    finally:
        await rt.close()


@pytest.mark.parametrize("advanced", [False, True])
async def test_reloaded_unbound_schedules_never_advance_or_claim(
    tmp_path: Path, advanced: bool
) -> None:
    clock = FrozenClock(START)
    first = await _runtime(tmp_path, clock)
    try:
        assert first.scheduler
        sid = str((await first.new_session()).session_id)
        plan = _plan(first, sid, execution_root=None, max_runs=1)
        old = _plan(first, sid, execution_root=None, max_runs=1)
        row = build_trigger_record(
            old, scheduled_for=START, fired_at=START, reason=TriggerReason.SCHEDULED, fire_count=1
        )
        assert first.scheduler.scheduler_store.record_trigger(row) == (row, True)
        if advanced:
            old = first.scheduler.scheduler_store.advance_schedule(
                old.id,
                expected=old,
                next_fire_at=None,
                complete=True,
                fired_count=1,
                fired_at=START,
                now=START,
                last_trigger_id=row.id,
            )
            assert old.fire_count == 1 and old.status is ScheduleStatus.COMPLETED
    finally:
        await first.close()
    second = await _runtime(tmp_path, clock)
    try:
        assert second.scheduler and await second.scheduler.tick() == 0
        assert second.scheduler.list_triggers() == [row] and row.claimed_at is None
        assert second.scheduler.get_schedule(plan.id) == plan
        assert second.scheduler.get_schedule(old.id) == old
    finally:
        await second.close()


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
