"""`POST /sessions/{id}/cancel` 敏感入口守卫（W1 S-06 / F-14 / Q-01）。

管理写入要求「可信来源 + 本机回环 + 管理凭据」：
- 无 token → 403 ADMIN_TOKEN_INVALID；
- 跨源（恶意 Origin / Referer）→ 403 UNTRUSTED_ORIGIN，即使凭据正确；
- 非回环客户端 → 403 LOCAL_LOOPBACK_ONLY；
- 「回环 + token、无 Origin」的本地 CLI / 桌面路径照常可用（Q-01）。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, tool_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.bootstrap.persistent import PersistentTaskDriver
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.kernel.cancel import CancelCause
from universal_agent.kernel.goal import Goal, GoalPhase
from universal_agent.kernel.task import UnifiedTaskStatus
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.security.contracts import ApprovalStatus
from universal_agent.security.permission import ApprovalRequest, DangerLevel, PermissionMode
from universal_agent.session.goal import fold_goal
from universal_agent.session.log import SessionLog
from universal_agent.task.driver import RoundDisposition

SELECTION = ModelSelection(provider="fake", model="m")
LOOPBACK = ("127.0.0.1", 50000)
REMOTE = ("203.0.113.9", 50000)


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
    )


async def _runtime(tmp_path: Path) -> tuple[Runtime, str]:
    fake = FakeLlm([])
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(_settings(tmp_path), llm=registry)
    log = await runtime.new_session(title="cancel-guard")
    return runtime, str(log.session_id)


def test_cancel_requires_admin_token_on_loopback(tmp_path: Path) -> None:
    runtime, sid = asyncio.run(_runtime(tmp_path))
    app = create_app(_settings(tmp_path), runtime=runtime)
    token = app.state.admin_token  # type: ignore[attr-defined]
    try:
        with TestClient(app, client=LOOPBACK) as client:
            # 无 token（无论带不带请求体）一律 403，不进入取消逻辑。
            no_body = client.post(f"/sessions/{sid}/cancel")
            assert no_body.status_code == 403, no_body.text
            assert no_body.json()["detail"]["code"] == "ADMIN_TOKEN_INVALID"

            wrong = client.post(
                f"/sessions/{sid}/cancel",
                headers={"x-ua-control-token": "wrong-token"},
                json={"scope": "all"},
            )
            assert wrong.status_code == 403
            assert wrong.json()["detail"]["code"] == "ADMIN_TOKEN_INVALID"

            # 回环 + token + 无 Origin：本地 CLI / 桌面路径照常通过（旧响应形状保持）。
            ok = client.post(
                f"/sessions/{sid}/cancel",
                headers={"x-ua-control-token": token},
            )
            assert ok.status_code == 200, ok.text
            assert ok.json() == {"cancelled": False}

            ok_scoped = client.post(
                f"/sessions/{sid}/cancel",
                headers={"x-ua-control-token": token},
                json={"scope": "all", "reason": "用户停止"},
            )
            assert ok_scoped.status_code == 200, ok_scoped.text
            body = ok_scoped.json()
            assert body["scope"] == "all"
            assert body["cancelled"] is False
    finally:
        asyncio.run(runtime.close())


def test_cancel_rejects_cross_origin_even_with_valid_token(tmp_path: Path) -> None:
    runtime, sid = asyncio.run(_runtime(tmp_path))
    app = create_app(_settings(tmp_path), runtime=runtime)
    token = app.state.admin_token  # type: ignore[attr-defined]
    try:
        with TestClient(app, client=LOOPBACK) as client:
            for bad_source in (
                {"Origin": "https://evil.example"},
                {"Referer": "https://evil.example/page"},
            ):
                blocked = client.post(
                    f"/sessions/{sid}/cancel",
                    headers={"x-ua-control-token": token, **bad_source},
                    json={"scope": "all"},
                )
                assert blocked.status_code == 403, blocked.text
                assert blocked.json()["detail"]["code"] == "UNTRUSTED_ORIGIN"

            # 本机回环来源（同源页面）通过。
            ok = client.post(
                f"/sessions/{sid}/cancel",
                headers={"x-ua-control-token": token, "Origin": "http://127.0.0.1:5173"},
            )
            assert ok.status_code == 200, ok.text
            assert ok.json() == {"cancelled": False}
    finally:
        asyncio.run(runtime.close())


def test_cancel_rejects_non_loopback_client_even_with_valid_token(tmp_path: Path) -> None:
    runtime, sid = asyncio.run(_runtime(tmp_path))
    app = create_app(_settings(tmp_path), runtime=runtime)
    token = app.state.admin_token  # type: ignore[attr-defined]
    try:
        with TestClient(app, client=REMOTE) as remote:
            blocked = remote.post(
                f"/sessions/{sid}/cancel",
                headers={"x-ua-control-token": token},
            )
            assert blocked.status_code == 403, blocked.text
            assert blocked.json()["detail"]["code"] == "LOCAL_LOOPBACK_ONLY"

            # 非回环 + 跨源同样拒绝（来源校验先于回环校验，错误码为 UNTRUSTED_ORIGIN）。
            cross = remote.post(
                f"/sessions/{sid}/cancel",
                headers={"x-ua-control-token": token, "Origin": "https://evil.example"},
            )
            assert cross.status_code == 403
            assert cross.json()["detail"]["code"] == "UNTRUSTED_ORIGIN"
    finally:
        asyncio.run(runtime.close())


@asynccontextmanager
async def _driving(tmp_path: Path, *, ask: bool = False):
    config = _settings(tmp_path).model_copy(
        update={
            "task_driver": True,
            "permission": PermissionMode.ASK if ask else PermissionMode.ALLOW,
            "scheduler_poll_s": 3600.0,
            "event_poll_s": 3600.0,
        }
    )
    fake = FakeLlm(
        [tool_stream([("same", "write_file", {"path": "new.txt", "content": "x"})])] if ask else []
    )
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    rt = await Runtime.create(config, llm=registry)
    app = create_app(config, runtime=rt)
    started: list[PersistentTaskDriver] = []
    # 仅替换启动轮询的入口。宿主、锁、常驻 Agent 和每次手动 sweep 都来自生产装配。
    with patch.object(PersistentTaskDriver, "start", lambda instance: started.append(instance)):
        async with app.router.lifespan_context(app):
            log = await rt.new_session(title="cancel")
            log.goal_change(Goal(id="g1", objective="报告"), operation="create", turn=0, step=0)
            await log.flush(durable=True)
            transport = httpx.ASGITransport(app=app, client=LOOPBACK)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
                headers={"x-ua-control-token": app.state.admin_token},
            ) as client:
                yield client, rt, str(log.session_id), started[0], fake


@asynccontextmanager
async def _queued(driver, sid):
    entered, release = asyncio.Event(), asyncio.Event()
    original = driver._host.with_session

    async def before_lock(session_id, body):
        entered.set()
        await release.wait()
        return await original(session_id, body)

    with patch.object(driver._host, "with_session", before_lock):
        try:
            assert await driver.sweep_once() == [sid]
            await asyncio.wait_for(entered.wait(), 5)
            yield
        finally:
            release.set()


async def _pending(rt, sid):
    return await rt.authorization.request_approval(
        ApprovalRequest(
            session_id=sid,
            tool_call_id="same",
            tool="write_file",
            arguments={"path": "old.txt"},
            danger=DangerLevel.WRITE,
            reason="other request",
        )
    )


@pytest.mark.parametrize("scope", [None, "turn", "driver", "all"])
async def test_scope_when_held_by_non_driver(tmp_path: Path, scope: str | None) -> None:
    async with _driving(tmp_path) as (client, rt, sid, driver, fake):
        state = driver._host._state
        task = rt.unified_tasks.create(
            "formal", "正式", "不可代跑", session_id=sid, workspace=str(tmp_path)
        )
        pending = await _pending(rt, sid)
        runner, member = Mock(), Mock()
        state.runners[sid] = runner
        state.group_runs[sid] = {"runners": {"member": member}}
        stops_driver = scope in ("all", "driver")
        async with state.lock(sid):
            async with _queued(driver, sid):
                url = f"/sessions/{sid}/cancel"
                if scope is None:
                    response = await client.post(url)
                    assert response.json() == {"cancelled": True}
                else:
                    response = await client.post(
                        url, json={} if scope == "all" else {"scope": scope}
                    )
                    assert response.status_code == 200, response.text
                    assert response.json() == {
                        "cancelled": scope != "driver",
                        "scope": scope,
                        "driver_inflight": True,
                        "driver_stopped": stops_driver,
                        "task_paused": stops_driver,
                        "goal_paused": False,
                        "goal": None,
                        "approvals_rejected": int(scope == "all"),
                    }
            report = (await asyncio.wait_for(driver.await_rounds(), 5))[sid]
            assert not report.ran and not driver.completed_rounds
            assert report.detail == (
                "user stop before dispatch" if stops_driver else "session busy"
            )
        for handle in (runner, member):
            if scope == "driver":
                handle.cancel.assert_not_called()
            else:
                handle.cancel.assert_called_once_with(CancelCause.USER, reason="http cancel")
        assert rt.approvals.get(pending.id).status is (
            ApprovalStatus.REJECTED if scope == "all" else ApprovalStatus.PENDING
        )
        assert task.status is (
            UnifiedTaskStatus.PAUSED if stops_driver else UnifiedTaskStatus.ACTIVE
        )
        assert not rt.unified_tasks.has_any_dispatch(task.id)
        assert fold_goal((await rt.open_session(sid)).events).phase is GoalPhase.ACTIVE
        assert not fake.calls
        state.runners.pop(sid)
        state.group_runs.pop(sid)
        if stops_driver:
            assert await driver.sweep_once() == []


async def test_queue_stop_does_not_cancel_a_real_foreground_approval(tmp_path: Path) -> None:
    async with _driving(tmp_path, ask=True) as (client, rt, sid, driver, fake):
        async with _queued(driver, sid):
            front = asyncio.create_task(
                client.post(f"/sessions/{sid}/messages", json={"text": "前台操作", "max_steps": 1})
            )
            try:
                approval = (await rt.approvals.wait_for_pending(wait_s=5))[0]
                runner = driver._host._state.runners[sid]
                response = await client.post(f"/sessions/{sid}/cancel", json={"scope": "driver"})
                receipt = response.json()
                assert receipt["driver_stopped"] and receipt["goal_paused"]
                assert not receipt["cancelled"] and receipt["approvals_rejected"] == 0
                assert not runner.cancel_token.cancelled and not front.done()
                assert rt.approvals.pending(sid) == [approval]
                assert await rt.approvals.resolve(approval.id, approved=False, actor="user")
                result = await asyncio.wait_for(front, 5)
                assert result.status_code == 200 and result.json()["reason"] != "aborted"
            finally:
                front.cancel()
                await asyncio.gather(front, return_exceptions=True)
        assert not (await driver.await_rounds())[sid].ran and fake.calls == 1
        assert not (tmp_path / "new.txt").exists()
        assert fold_goal((await rt.open_session(sid)).events).phase is GoalPhase.PAUSED


@pytest.mark.parametrize("change", ["revision", "replacement", "goal_to_task"])
async def test_stop_does_not_retarget_a_queued_generation(tmp_path: Path, change: str) -> None:
    async with _driving(tmp_path) as (client, rt, sid, driver, fake):
        tasks = rt.unified_tasks
        if change != "goal_to_task":
            tasks.create("a", "旧", "旧任务", session_id=sid, workspace=str(tmp_path))
        async with _queued(driver, sid):
            if change == "revision":
                tasks.pause("a")
                tasks.resume("a")
            else:
                tasks.create("b", "新", "新任务", session_id=sid, workspace=str(tmp_path))
            before = [task.model_dump() for task in tasks.list_tasks()]
            response = await client.post(f"/sessions/{sid}/cancel", json={"scope": "driver"})
            assert response.status_code == 200
            assert response.json()["driver_inflight"]
            for field in ("cancelled", "driver_stopped", "goal_paused", "task_paused"):
                assert response.json()[field] is False
        assert not (await driver.await_rounds())[sid].ran and not fake.calls
        assert [task.model_dump() for task in tasks.list_tasks()] == before
        assert fold_goal((await rt.open_session(sid)).events).phase is GoalPhase.ACTIVE


async def test_pause_save_failure_preserves_live_parent_and_child(tmp_path: Path) -> None:
    async with _driving(tmp_path) as (client, rt, sid, driver, fake):
        tasks = rt.unified_tasks
        parent = tasks.create("parent", "父", "暂停", session_id=sid)
        child = tasks.create("child", "子", "暂停", parent_id=parent.id)
        previous = [item.model_dump() for item in (parent, child)]
        async with _queued(driver, sid):
            with patch.object(tasks, "_save", side_effect=OSError("private detail")):
                response = await client.post(f"/sessions/{sid}/cancel", json={"scope": "driver"})
            assert response.status_code == 503 and "private detail" not in response.text
        assert not (await driver.await_rounds())[sid].ran and not fake.calls
        assert tasks.get(parent.id) is parent and tasks.get(child.id) is child
        assert [item.model_dump() for item in (parent, child)] == previous
        retry = await client.post(f"/sessions/{sid}/cancel", json={"scope": "driver"})
        assert retry.json()["task_paused"] and not retry.json()["driver_stopped"]
        assert parent.status is child.status is UnifiedTaskStatus.PAUSED
        assert child.pause_from_parent


async def test_readonly_member_turn_is_never_repaired_on_driver_stop(tmp_path: Path) -> None:
    async with _driving(tmp_path) as (client, rt, sid, driver, _fake):
        member = await rt.new_session(parent_session=sid, readonly=True)
        child = str(member.session_id)
        member.turn_start(1)
        await member.flush(durable=True)
        state = driver._host._state
        runner = Mock()
        state.runners[child] = runner
        try:
            response = await client.post(f"/sessions/{child}/cancel", json={"scope": "driver"})
            assert response.status_code == 200 and not response.json()["cancelled"]
            runner.cancel.assert_not_called()
            assert child not in state.residents
            assert (await rt.open_session(child)).events == member.events
        finally:
            state.runners.pop(child)


async def test_stop_during_failed_checkpoint_keeps_one_writer_and_retries_prefix(
    tmp_path: Path,
) -> None:
    async with _driving(tmp_path) as (client, rt, sid, driver, fake):
        started, release = asyncio.Event(), asyncio.Event()
        flush = SessionLog.flush

        async def fail_writes(log, *, durable=False):
            if log.events and log.events[-1].data.get("operation") in ("round_start", "pause"):
                started.set()
                await release.wait()
                raise OSError("storage offline")
            await flush(log, durable=durable)

        with patch.object(SessionLog, "flush", fail_writes):
            try:
                assert await driver.sweep_once() == [sid]
                await asyncio.wait_for(started.wait(), 5)
                response = await client.post(f"/sessions/{sid}/cancel", json={"scope": "driver"})
                assert response.json()["cancelled"] and not response.json()["goal_paused"]
            finally:
                release.set()
            assert (await asyncio.wait_for(driver.await_rounds(), 5))[sid].detail == "driver error"
            state = driver._host._state
            resident = state.residents[sid][0]
            assert resident.has_unflushed and fold_goal(resident.events).phase is GoalPhase.PAUSED
            state.stale.add(sid)
            retry = await client.post(f"/sessions/{sid}/cancel", json={"scope": "driver"})
            assert retry.status_code == 503 and state.residents[sid][0] is resident
        retry = await client.post(f"/sessions/{sid}/cancel", json={"scope": "driver"})
        assert retry.json()["goal_paused"] and not resident.has_unflushed
        events = (await rt.open_session(sid)).events
        assert [e.data["operation"] for e in events if "operation" in e.data] == [
            "create",
            "round_start",
            "pause",
        ]
        assert fold_goal(events).rounds_started == 1 and not fake.calls
        assert await driver.sweep_once() == []


async def test_failed_goal_pause_flush_needs_durable_confirmation(tmp_path: Path) -> None:
    async with _driving(tmp_path) as (client, rt, sid, driver, fake):
        url = f"/sessions/{sid}/cancel"
        flush = SessionLog.flush

        async def fail_pause(log, *, durable=False):
            if log.events and log.events[-1].data.get("operation") == "pause":
                raise OSError("private detail")
            await flush(log, durable=durable)

        with patch.object(SessionLog, "flush", fail_pause):
            async with _queued(driver, sid):
                first = await client.post(url, json={"scope": "driver"})
                assert first.status_code == 503 and "private detail" not in first.text
            assert not (await driver.await_rounds())[sid].ran
            retry = await client.post(url, json={"scope": "driver"})
            assert retry.status_code == 503
        result = await client.post(url, json={"scope": "driver"})
        assert result.json()["goal_paused"] and not result.json()["driver_stopped"]
        events = (await rt.open_session(sid)).events
        assert sum(e.data.get("operation") == "pause" for e in events) == 1
        assert fold_goal(events).phase is GoalPhase.PAUSED and not fake.calls


async def test_unconfirmed_pause_blocks_handoff_and_can_retry_while_requeued(
    tmp_path: Path,
) -> None:
    async with _driving(tmp_path) as (client, rt, sid, driver, fake):
        url = f"/sessions/{sid}"
        card = {"id": "codex", "available": True, "enabled": True, "executable": "fake"}
        state = driver._host._state

        async def external(*, log, prompt, **_kwargs):
            assert sid not in state.residents and fold_goal(log.events).phase is GoalPhase.PAUSED
            log.user_message(prompt)
            await log.flush(durable=True)
            result = Mock()
            result.model_dump.return_value = {"accepted": True}
            return result

        with (
            patch(
                "universal_agent.interfaces.api.app.AgentHubStore.view",
                return_value={"items": [card]},
            ),
            patch(
                "universal_agent.interfaces.api.app.run_external_turn", side_effect=external
            ) as run,
        ):
            # Keep the outage active while the prevented host reacquires the log.
            # Otherwise the original writer legitimately confirms the pause first.
            with patch.object(SessionLog, "flush", side_effect=OSError("save failed")):
                async with _queued(driver, sid):
                    first = await client.post(f"{url}/cancel", json={"scope": "driver"})
                    assert first.status_code == 503
                assert not (await driver.await_rounds())[sid].ran
                resident = state.residents[sid][0]
                assert (
                    resident.has_unflushed and fold_goal(resident.events).phase is GoalPhase.PAUSED
                )
                blocked = await client.patch(f"{url}/agent", json={"agent_id": "codex"})
                assert (
                    blocked.status_code == 409
                    and blocked.json()["detail"]["code"] == "SESSION_BUSY"
                )
                disk = await rt.open_session(sid)
                assert (
                    disk.meta.agent_id is None and fold_goal(disk.events).phase is GoalPhase.ACTIVE
                )
            async with _queued(driver, sid):
                retry = await client.post(f"{url}/cancel", json={"scope": "driver"})
                assert retry.status_code == 200
                assert retry.json()["goal_paused"] and retry.json()["driver_stopped"]
                assert not resident.has_unflushed
            assert not (await driver.await_rounds())[sid].ran
            switched = await client.patch(f"{url}/agent", json={"agent_id": "codex"})
            assert switched.status_code == 200 and switched.json()["agent_id"] == "codex"
            sent = await client.post(f"{url}/messages", json={"text": "after pause"})
            assert sent.status_code == 200 and sent.json() == {"accepted": True}
            run.assert_awaited_once()
            events = (await rt.open_session(sid)).events
            assert [e.seq for e in events] == list(range(len(events)))
            assert sum(e.data.get("operation") == "pause" for e in events) == 1
            assert events[-2].data["operation"] == "pause" and events[-1].type == "user/message"
            assert not fake.calls


async def test_recovered_pause_flush_confirms_before_handoff_without_running(
    tmp_path: Path,
) -> None:
    async with _driving(tmp_path) as (client, rt, sid, driver, fake):
        state = driver._host._state
        async with _queued(driver, sid):
            with patch.object(SessionLog, "flush", side_effect=OSError("save failed")):
                first = await client.post(f"/sessions/{sid}/cancel", json={"scope": "driver"})
                assert first.status_code == 503
            resident = state.residents[sid][0]
            assert resident.has_unflushed and fold_goal(resident.events).phase is GoalPhase.PAUSED
            disk = await rt.open_session(sid)
            assert fold_goal(disk.events).phase is GoalPhase.ACTIVE
        report = (await driver.await_rounds())[sid]
        assert not report.ran and report.detail == "user stop before dispatch"
        assert not resident.has_unflushed and not fake.calls
        disk = await rt.open_session(sid)
        assert fold_goal(disk.events).phase is GoalPhase.PAUSED and disk.meta.agent_id is None
        assert sum(e.data.get("operation") == "pause" for e in disk.events) == 1
        card = {"id": "codex", "available": True, "enabled": True, "executable": "fake"}
        with patch(
            "universal_agent.interfaces.api.app.AgentHubStore.view", return_value={"items": [card]}
        ):
            switched = await client.patch(f"/sessions/{sid}/agent", json={"agent_id": "codex"})
        assert switched.status_code == 200 and switched.json()["agent_id"] == "codex"
        assert sid not in state.residents and not fake.calls


async def test_stop_during_resident_recovery_pauses_without_starting(tmp_path: Path) -> None:
    async with _driving(tmp_path) as (client, rt, sid, driver, fake):
        restoring, stopped, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        resume, stop = rt.resume_session, driver.request_user_stop

        async def recover(session_id):
            restoring.set()
            await release.wait()
            return await resume(session_id)

        @contextmanager
        def intercept(session_id, reason):
            with stop(session_id, reason) as hit:
                stopped.set()
                yield hit

        with (
            patch.object(rt, "resume_session", recover),
            patch.object(driver, "request_user_stop", intercept),
        ):
            try:
                assert await driver.sweep_once() == [sid]
                await asyncio.wait_for(restoring.wait(), 5)
                request = asyncio.create_task(
                    client.post(f"/sessions/{sid}/cancel", json={"scope": "driver"})
                )
                await asyncio.wait_for(stopped.wait(), 5)
            finally:
                release.set()
            response = await asyncio.wait_for(request, 5)
        receipt = response.json()
        assert receipt["goal_paused"] and not receipt["cancelled"] and receipt["driver_stopped"]
        assert receipt["driver_inflight"] and receipt["goal"]["phase"] == "paused"
        assert not (await driver.await_rounds())[sid].ran and not fake.calls
        events = (await rt.open_session(sid)).events
        assert [e.data["operation"] for e in events if "operation" in e.data] == ["create", "pause"]
        assert fold_goal(events).rounds_started == 0 and await driver.sweep_once() == []
        assert any(
            item["type"] == "task/changed" and item["data"]["reason"] == "cancel_driver"
            for item in driver._host._state.notice_history.items()
        )


async def test_goal_checkpoint_signal_is_not_a_pause_receipt_and_replays_once(
    tmp_path: Path,
) -> None:
    async with _driving(tmp_path) as (client, rt, sid, driver, fake):
        flushed, release = asyncio.Event(), asyncio.Event()
        flush = SessionLog.flush

        async def checkpoint(log, *, durable=False):
            await flush(log, durable=durable)
            if log.events and log.events[-1].data.get("operation") == "round_start":
                flushed.set()
                await release.wait()

        url = f"/sessions/{sid}/events"
        before = (await client.get(url)).json()
        with patch.object(SessionLog, "flush", checkpoint):
            try:
                assert await driver.sweep_once() == [sid]
                await asyncio.wait_for(flushed.wait(), 5)
                # 事件连接分段补读本身不取消后台。显式停止命中检查点的 IDLE Agent。
                middle = (await client.get(url, params={"after_seq": before["latest_seq"]})).json()
                assert [
                    e["data"]["operation"] for e in middle["events"] if e["type"] == "goal/change"
                ] == ["round_start"]
                runner = driver._host._state.runners[sid]
                assert not runner.cancel_token.cancelled
                with patch.object(runner, "cancel", wraps=runner.cancel) as cancel:
                    response = await client.post(f"/sessions/{sid}/cancel", json={})
                    cancel.assert_called_once()
                receipt = response.json()
                assert (
                    receipt["cancelled"]
                    and receipt["driver_inflight"]
                    and receipt["driver_stopped"]
                )
                assert not receipt["goal_paused"] and not receipt["task_paused"]
            finally:
                release.set()
            report = (await asyncio.wait_for(driver.await_rounds(), 5))[sid]
        assert report.disposition is RoundDisposition.PAUSE and not report.ran and not fake.calls
        tail = (await client.get(url, params={"after_seq": middle["latest_seq"]})).json()
        assert [e["data"]["operation"] for e in tail["events"] if e["type"] == "goal/change"] == [
            "pause"
        ]
        combined = [*before["events"], *middle["events"], *tail["events"]]
        assert combined == (await client.get(url)).json()["events"]
        assert len({e["seq"] for e in combined}) == len(combined)
        goal = fold_goal((await rt.open_session(sid)).events)
        assert goal and goal.phase is GoalPhase.PAUSED and goal.rounds_started == 1
        assert await driver.sweep_once() == []


async def test_real_driver_stop_rejects_only_its_waiter_not_same_call_id(tmp_path: Path) -> None:
    async with _driving(tmp_path, ask=True) as (client, rt, sid, driver, fake):
        unrelated = await _pending(rt, sid)
        assert await driver.sweep_once() == [sid]
        pending = await rt.approvals.wait_for_pending(wait_s=5)
        owned = next(item for item in pending if item.id != unrelated.id)
        assert unrelated.tool_call_id == owned.tool_call_id
        response = await client.post(f"/sessions/{sid}/cancel", json={"scope": "driver"})
        assert response.status_code == 200
        receipt = response.json()
        assert receipt["driver_stopped"] and receipt["cancelled"] and not receipt["goal_paused"]
        assert receipt["approvals_rejected"] == 1
        report = (await asyncio.wait_for(driver.await_rounds(), 5))[sid]
        assert report.ran and report.disposition is RoundDisposition.PAUSE
        assert rt.approvals.get(owned.id).status is ApprovalStatus.REJECTED
        assert rt.approvals.pending(sid) == [unrelated]
        assert not (tmp_path / "new.txt").exists() and fake.calls == 1
        assert fold_goal((await rt.open_session(sid)).events).phase is GoalPhase.PAUSED
