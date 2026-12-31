"""Local fixture identities, fake LLM and temporary data only. No real shell or voice engine."""

from __future__ import annotations

import asyncio
import base64
import threading
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse
from starlette.websockets import WebSocketDisconnect

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api import routes_terminal
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.notification.contracts import NoticeSource, NoticeType
from universal_agent.notification.service import NoticeRequest
from universal_agent.scheduler.contracts import (
    ScheduleKind,
    ScheduleTiming,
    ScheduleType,
    TriggerReason,
    TriggerStatus,
    build_trigger_record,
)
from universal_agent.security.permission import ApprovalRequest, DangerLevel

LOCAL = ("127.0.0.1", 50400)
CONTROL = "isolated-desktop-test"
SESSION = "/api/auth/session"


async def _build(root: Path) -> Runtime:
    data = root / ".ua"
    settings = Settings(
        workspace=root,
        data_dir=data,
        env_file=root / ".env",
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        task_driver=False,
        heartbeat_enabled=False,
        proactive_enabled=False,
    )
    registry = LlmRegistry()
    registry.register(
        FakeLlm([]), name="fake", make_default=ModelSelection(provider="fake", model="m")
    )
    return await Runtime.create(settings, llm=registry)


@pytest.fixture
def desktop(tmp_path: Path) -> Iterator[TestClient]:
    runtime = asyncio.run(_build(tmp_path))
    app = create_app(runtime.settings, runtime=runtime, control_token=CONTROL)
    app.state.ua_runtime = runtime
    with TestClient(app, client=LOCAL) as client:
        yield client


def _desktop(client: TestClient) -> dict[str, Any]:
    response = client.get("/api/admin/session", headers={"x-ua-control-token": CONTROL})
    assert response.status_code == 200
    assert CONTROL not in response.headers["set-cookie"] and CONTROL not in response.text
    assert "httponly" in response.headers["set-cookie"].lower()
    assert "samesite=strict" in response.headers["set-cookie"].lower()
    assert "no-store" in response.headers["cache-control"]
    return client.get(SESSION).json()


def _pair(client: TestClient, peer: TestClient) -> dict[str, Any]:
    ticket = client.post("/api/auth/pair-codes")
    assert ticket.status_code == 200
    payload = {"code": ticket.json()["code"], "device_name": "手机"}
    response = peer.post(SESSION, json=payload)
    assert response.status_code == 200
    assert "credential_digest" not in response.text
    assert peer.post(SESSION, json=payload).status_code == 403
    return response.json()


def test_prompt_schedules_bind_both_sessions_before_paging_and_project_last_receipt(
    desktop: TestClient,
) -> None:
    _desktop(desktop)
    runtime = desktop.app.state.ua_runtime  # type: ignore[attr-defined]
    sid = desktop.post("/sessions", json={"title": "owned"}).json()["session_id"]
    engine = runtime.scheduler
    assert desktop.portal is not None
    desktop.portal.call(runtime.reminders.stop)  # 构造历史时不允许宿主后台抢先认领。
    moment = engine.clock.now() + timedelta(days=2)
    timing = ScheduleTiming(
        type=ScheduleType.FIXED_INTERVAL, first_fire_at=moment, interval_seconds=60
    )

    def add(name: str, source: str | None, target: str) -> Any:
        return engine.create_schedule(
            schedule_id=name,
            kind=ScheduleKind.SCHEDULE,
            timing=timing,
            timezone="Asia/Shanghai",
            payload={
                "name": name,
                "prompt": "private prompt",
                "created_by": source,
                "session_id": target,
                "execution_root": "private root",
            },
        )

    hidden = [add("a", None, sid), add("b", "old", sid), add("c", sid, "old")]
    plan = add("visible", sid, sid)
    add("visible2", sid, sid)
    store = engine.scheduler_store
    for definition in [*hidden, plan]:
        row = build_trigger_record(
            definition,
            scheduled_for=moment,
            fired_at=moment,
            fire_count=1,
            reason=TriggerReason.SCHEDULED,
        )
        store.record_trigger(row)
        store.advance_schedule(
            definition.id,
            expected=definition,
            fired_count=1,
            fired_at=moment,
            next_fire_at=moment + timedelta(minutes=1),
            complete=False,
            now=moment,
            last_trigger_id=row.id,
        )
        claimed = store.claim_prompt(row, now=moment)
        assert claimed is not None
        store.transition_trigger(
            row.id, TriggerStatus.FAILED, detail="busy", now=moment, claim=claimed
        )

    page = desktop.get("/schedules?kind=schedule&limit=1").json()
    assert page["total"] == 2 and page["next_cursor"]
    assert [item["id"] for item in page["items"]] == ["visible2"]
    for definition in hidden:
        url = f"/schedules/{definition.id}"
        assert desktop.get(url).status_code == 404
        assert desktop.get(f"{url}/triggers").status_code == 404
        assert desktop.get(f"/triggers?schedule_id={definition.id}").json()["total"] == 0
        for action in ("pause", "resume", "cancel"):
            assert desktop.post(f"{url}/{action}").status_code == 404
        assert desktop.get(url, headers={"x-ua-control-token": CONTROL}).status_code == 200
    response = desktop.get("/schedules/visible")
    view = response.json()["schedule"]
    assert view["payload"] == {"name": "visible"} and "private" not in response.text
    assert view["timezone"] == "Asia/Shanghai" and view["missed_policy"] == "coalesce"
    assert view["last_trigger"]["id"] == row.id and view["last_trigger"]["detail"] == "busy"
    assert view["last_trigger"]["status"] == "failed" and view["last_trigger"]["processed_at"]
    history = desktop.get("/triggers?kind=schedule")
    assert history.json()["total"] == 1 and "private" not in history.text
    assert desktop.get("/schedules/visible/triggers").json()["items"] == history.json()["items"]
    paused = desktop.post("/schedules/visible/pause")
    assert paused.json()["schedule"]["status"] == "paused" and "private" not in paused.text
    assert paused.json()["schedule"]["last_trigger"]["schedule_version"] == 1
    with pytest.raises(ValueError, match="changed"):
        engine.cancel_schedule(plan.id, expected_version=plan.version)
    assert desktop.get("/schedules/visible").json()["schedule"]["status"] == "paused"

    # 先前不可见的快照不随新版本获权；原本可见的快照也受当前定义约束。
    engine.modify_schedule("b", payload=dict(plan.payload))
    rebound = desktop.get("/schedules/b").json()["schedule"]
    assert rebound["last_trigger"] is None and rebound["history_unavailable"] is True
    assert desktop.get("/schedules/b/triggers").json()["total"] == 0
    engine.modify_schedule("visible", payload=dict(hidden[2].payload))
    assert desktop.get("/triggers?kind=schedule").json()["total"] == 0
    assert desktop.get("/schedules/visible").status_code == 404
    assert desktop.get("/schedules/visible/triggers").status_code == 404
    assert desktop.post("/schedules/visible/resume").status_code == 404

    def switch_before_pause(sid: str, *, expected_version: int) -> Any:
        engine.modify_schedule(sid, payload={**plan.payload, "name": "revised"})
        return store.pause_schedule(sid, now=moment, expected_version=expected_version)

    with patch.object(engine, "pause_schedule", side_effect=switch_before_pause):
        assert desktop.post("/schedules/b/pause").status_code == 409
    assert desktop.get("/schedules/b").json()["schedule"]["status"] == "active"


def test_devices_only_see_bound_objects_after_restart(tmp_path: Path) -> None:
    runtime = asyncio.run(_build(tmp_path))
    legacy = asyncio.run(runtime.new_session(title="legacy"))
    old = legacy.meta.session_id
    runtime.unified_tasks.create("legacy-task", "legacy task", "old")
    app = create_app(runtime.settings, runtime=runtime, control_token=CONTROL)
    with TestClient(app, client=LOCAL) as client:
        owner = _desktop(client)
        assert client.get("/sessions").json() == []
        for path in (
            f"/sessions/{old}",
            f"/sessions/{old}/status",
            f"/sessions/{old}/events",
            f"/task-views/goal:{old}",
            "/tasks/legacy-task",
            "/tasks/legacy-task/history",
            "/task-views/legacy-task",
        ):
            assert client.get(path).status_code == 404, path
        assert client.delete(f"/sessions/{old}").status_code == 404
        assert (
            client.get(f"/sessions/{old}", headers={"x-ua-control-token": CONTROL}).status_code
            == 200
        )
        sid = client.post("/sessions", json={"title": "owned"}).json()["session_id"]
        payload = {"task_id": "owned-task", "name": "report", "objective": "write report"}
        assert client.post("/tasks", json={**payload, "session_id": old}).status_code == 404
        assert client.post("/tasks", json=payload).status_code == 200
        assert (
            client.post(
                "/tasks", json={**payload, "task_id": "bound-task", "session_id": sid}
            ).status_code
            == 200
        )
        data = base64.b64encode(b"restart fixture").decode("ascii")
        url = client.post(
            f"/sessions/{sid}/attachments", json={"name": "note.txt", "data_base64": data}
        ).json()["url"]
    rebuilt = asyncio.run(_build(tmp_path))
    with TestClient(
        create_app(rebuilt.settings, runtime=rebuilt, control_token=CONTROL), client=LOCAL
    ) as client:
        assert _desktop(client)["owner_id"] == owner["owner_id"]
        assert [row["session_id"] for row in client.get("/sessions").json()] == [sid]
        assert client.get(url).content == b"restart fixture"
        assert {row["id"] for row in client.get("/tasks").json()["tasks"]} == {
            "owned-task",
            "bound-task",
        }
        assert "legacy-task" not in client.get("/task-views").text
        assert client.get("/tasks/owned-task").status_code == 200
        assert client.delete(f"/sessions/{sid}").status_code == 200
        assert client.get(url).status_code == 404
        assert client.get("/tasks/bound-task").status_code == 404
        assert client.get("/tasks/owned-task").status_code == 200


def test_persistent_inbox_scopes_feedback_and_restores_read_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = asyncio.run(_build(tmp_path))
    legacy = asyncio.run(runtime.new_session(title="unbound")).meta.session_id
    runtime.unified_tasks.create("unbound-task", "旧任务", "旧记录")
    app = create_app(runtime.settings, runtime=runtime, control_token=CONTROL)

    def publish(sid: str, task: str | None, label: str) -> str:
        note = asyncio.run(
            runtime.notifications.raise_notice(
                NoticeRequest(
                    source=NoticeSource.TASK,
                    type=NoticeType.TASK_COMPLETED,
                    title=label,
                    body=label,
                    session_id=sid,
                    task_id=task,
                    channels=["inapp"],
                )
            )
        )
        assert note is not None
        return str(note.id)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("private-fault-detail")

    with TestClient(app, client=LOCAL) as desktop:
        _desktop(desktop)
        sid = desktop.post("/sessions", json={"title": "项目"}).json()["session_id"]
        task = {"task_id": "daily", "name": "报告", "objective": "检查", "session_id": sid}
        assert desktop.post("/tasks", json=task).status_code == 200
        first = publish(sid, "daily", "今日结果")
        unbound = publish(legacy, None, "未登记会话")
        mixed = publish(sid, "unbound-task", "未登记任务")
        peer = TestClient(app, client=LOCAL)
        _pair(desktop, peer)
        notes = peer.get("/notifications").json()
        assert [item["id"] for item in notes] == [first]
        assert notes[0]["task_id"] == "daily" and not notes[0]["feedback"]["read"]
        for hidden in (unbound, mixed):
            path = f"/notifications/{hidden}"
            assert peer.get(path).status_code == 404
            assert peer.post(f"{path}/feedback", json={"action": "mark_read"}).status_code == 404
            control = desktop.get(path, headers={"x-ua-control-token": CONTROL})
            assert control.status_code == 200 and not control.json()["feedback"]["read"]
        url = f"/notifications/{first}"
        with monkeypatch.context() as fault:
            fault.setattr("universal_agent.notification.store._atomic_write_text", fail)
            failed = peer.post(f"{url}/feedback", json={"action": "mark_read"})
            assert failed.status_code == 503 and "private-fault-detail" not in failed.text
        assert not desktop.get(url).json()["feedback"]["read"]
        assert peer.post(f"{url}/feedback", json={"action": "mark_read"}).json() == {"ok": True}
        assert desktop.get(url).json()["feedback"]["read"]
        for session_id in (sid, legacy):
            asyncio.run(
                runtime.notice_bus.emit(
                    "agent/notice", {"session_id": session_id, "text": session_id}
                )
            )
        history = peer.get("/notices/history?limit=1").json()
        assert history["items"][0]["session_id"] == sid and history["unread"] == 1
        assert peer.post("/notices/ack", json={}).json()["acked"] == history["items"][0]["id"]
        control_headers = {"x-ua-control-token": CONTROL}
        control_history = desktop.get("/notices/history", headers=control_headers).json()
        assert control_history["ack_id"] == 0 and control_history["last_id"] > history["last_id"]
        assert (
            desktop.post("/notices/ack", json={}, headers=control_headers).json()["acked"]
            == control_history["last_id"]
        )
        assert peer.get("/notices/history").json()["ack_id"] == history["last_id"]
        assert (
            desktop.post("/notifications/missing/resend", headers=control_headers).status_code
            == 409
        )
    rebuilt = asyncio.run(_build(tmp_path))
    with TestClient(
        create_app(rebuilt.settings, runtime=rebuilt, control_token=CONTROL), client=LOCAL
    ) as client:
        _desktop(client)
        assert client.get(url).json()["feedback"]["read"]
        assert client.post(f"{url}/feedback", json={"action": "mark_unread"}).json() == {"ok": True}
        assert not client.get(url).json()["feedback"]["read"]
        assert client.delete(f"/sessions/{sid}").status_code == 200
        assert client.get(url).status_code == 404
        assert client.get("/notifications").json() == []


def test_project_browser_hides_and_denies_private_paths(
    desktop: TestClient, tmp_path: Path
) -> None:
    _desktop(desktop)
    (tmp_path / "public.txt").write_text("public", encoding="utf-8")
    (tmp_path / ".env.local").write_text("fixture", encoding="utf-8")
    (tmp_path / "shortcut.txt").symlink_to(tmp_path / ".env.local")
    (tmp_path / ".ua" / "private.png").write_bytes(b"fixture")
    tree = desktop.get("/workspace/tree").json()
    names = {entry["name"] for entry in tree["entries"]}
    assert "public.txt" in names and not names.intersection({".env.local", "shortcut.txt", ".ua"})
    for path in (".env.local", "shortcut.txt", ".ua/private.png", ".ua/authorization.json"):
        assert desktop.get("/workspace/file", params={"path": path}).status_code == 403
    assert desktop.get("/workspace/tree", params={"path": ".ua"}).status_code == 403
    assert desktop.get("/media/file", params={"path": ".ua/private.png"}).status_code == 403
    assert (
        desktop.get("/workspace/file", params={"path": "public.txt"}).json()["content"] == "public"
    )


def test_default_guard_covers_routers_commands_and_streams(desktop: TestClient) -> None:
    assert desktop.get("/healthz").json() == {"status": "ok"}
    for path in (
        "/sessions",
        "/workspace/file?path=work.txt",
        "/notices",
        "/task-views",
        "/api/auth/devices",
        "/plugins",
        "/sessions/s1/events/stream",
    ):
        response = desktop.get(path)
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "ADMIN_TOKEN_INVALID"
    for path in ("/sessions", "/tasks", "/api/auth/pair-codes", "/sessions/s1/approvals/a1"):
        assert desktop.post(path, json={}).status_code == 403
    for path in ("/voice/stream", "/terminal/stream"):
        with pytest.raises(WebSocketDisconnect) as exc, desktop.websocket_connect(path):
            pytest.fail("anonymous socket accepted")
        assert exc.value.code == 4403
    desktop.cookies.set("ua_admin", CONTROL)
    assert desktop.get("/sessions").status_code == 403


def test_execution_trace_is_primary_only_and_does_not_grant_history(tmp_path: Path) -> None:
    rt = asyncio.run(_build(tmp_path))
    hidden = asyncio.run(rt.new_session(title="hidden"))
    hidden.turn_start(88, task_id="visible")
    asyncio.run(hidden.flush())
    app = create_app(rt.settings, runtime=rt, control_token=CONTROL)
    with TestClient(app, client=LOCAL) as desktop:
        _desktop(desktop)
        sid = desktop.post("/sessions", json={"title": "visible"}).json()["session_id"]
        task = {
            "task_id": "visible",
            "name": "report",
            "objective": "write report",
            "session_id": sid,
        }
        assert desktop.post("/tasks", json=task).status_code == 200
        log = asyncio.run(rt.open_session(sid))
        log.turn_start(2, task_id="visible")
        asyncio.run(log.flush())
        peer = TestClient(app, client=("192.0.2.9", 50400))
        device = _pair(desktop, peer)["device"]
        detail = peer.get("/task-views/visible")
        assert detail.status_code == 200
        assert detail.json()["execution_trace"] == {
            "task_id": "visible",
            "session_id": sid,
            "truncated": False,
            "turns": [{"turn": 2, "end_reason": None, "tools": []}],
        }
        assert hidden.meta.session_id not in detail.text
        assert peer.get("/tasks/visible/history").status_code == 403
        assert desktop.post(f"/api/auth/devices/{device['id']}/revoke").status_code == 204
        assert peer.get("/task-views/visible").status_code == 403
        assert desktop.delete(f"/sessions/{sid}").status_code == 200
        assert desktop.get("/task-views/visible").status_code == 404


def test_product_approval_identity_and_lost_receipt_recheck(desktop: TestClient) -> None:
    _desktop(desktop)
    sid = desktop.post("/sessions", json={"title": "审批"}).json()["session_id"]
    other = desktop.post("/sessions", json={"title": "无关"}).json()["session_id"]
    second = TestClient(desktop.app, client=LOCAL)
    device = _pair(desktop, second)["device"]
    remote = TestClient(desktop.app, client=("192.0.2.9", 50400))
    _pair(desktop, remote)
    svc = desktop.app.state.ua_runtime.authorization

    def create(session: str, path: str, call: str = "same") -> Any:
        return desktop.portal.call(
            svc.request_approval,
            ApprovalRequest(
                session_id=session,
                tool_call_id=call,
                tool="write_file",
                danger=DangerLevel.WRITE,
                arguments={"path": path, "token": "fake-private"},
                reason="review",
                source_member="成员A",
            ),
        )

    hidden = create("unbound", "secret-file")
    foreign = create(other, "other")
    first = create(sid, "a")
    next_item = create(sid, "b")
    url = "/authz/approvals?product=true"
    single = url + "&record_id=" + first.id
    decision = f"/authz/approvals/{first.id}/decide"
    legacy = f"/sessions/{sid}/approvals"
    rows = desktop.get(url)
    assert rows.status_code == 200 and "no-store" in rows.headers["cache-control"]
    assert {row["id"] for row in rows.json()} == {first.id, next_item.id, foreign.id}
    for value in ("fingerprint", "fake-private", "secret-file", hidden.id, "source_session_id"):
        assert value not in rows.text
    assert desktop.get(url + "&record_id=" + hidden.id).status_code == 404
    assert (
        desktop.post(f"/authz/approvals/{hidden.id}/decide", json={"approved": False}).status_code
        == 404
    )
    assert remote.get(single).status_code == 403
    assert remote.post(decision, json={"approved": True}).status_code == 403
    assert desktop.post(legacy + "/same", json={"approved": False}).status_code == 409
    assert desktop.post(decision, json={"approved": True, "version": 99}).status_code == 409
    [pending] = desktop.get(single).json()
    assert pending["status"] == "pending" and pending["version"] == first.version
    assert pending["id"] == first.id and pending["approval_id"] == "same"
    assert pending["source_member"] == "成员A" and pending["execution_root"] is None
    assert pending["arguments"]["token"] == "***"
    assert second.post(
        decision, json={"approved": False, "version": first.version, "scope": "once"}
    ).json() == {
        "resolved": True,
        "approval_id": first.id,
    }
    assert desktop.post(legacy + "/" + first.id, json={"approved": True}).status_code == 409
    assert (
        desktop.post(decision, json={"approved": True, "version": first.version}).status_code == 409
    )
    checked = desktop.get(single)
    assert "no-store" in checked.headers["cache-control"]
    [receipt] = checked.json()
    assert receipt["id"] == first.id and receipt["status"] == "rejected" and receipt["resolved_at"]
    assert not svc.list_tokens() and not svc.pending_resumes()
    assert {r["id"] for r in desktop.get(url).json()} == {foreign.id, next_item.id}
    assert desktop.post(f"/api/auth/devices/{device['id']}/revoke").status_code == 204
    assert second.get(single).status_code == 403
    # 旧客户端只能在自己的可见会话中匹配，其他会话较早登记的同号不能抢占。
    create(other, "elsewhere", "legacy")
    own = create(sid, "own", "legacy")
    assert desktop.post(legacy + "/legacy", json={"approved": False}).json() == {
        "resolved": True,
        "approval_id": own.id,
    }
    reserved = create(sid, "reserved", "apr_missing")
    assert desktop.post(legacy + "/apr_missing", json={"approved": False}).status_code == 404
    assert desktop.get(url + "&record_id=" + reserved.id).json()[0]["status"] == "pending"
    collision = create(sid, "collision", next_item.id)
    assert desktop.post(legacy + "/" + next_item.id, json={"approved": True}).status_code == 409
    for record in (next_item, collision):
        assert desktop.get(url + "&record_id=" + record.id).json()[0]["status"] == "pending"
    assert desktop.post(
        f"/authz/approvals/{collision.id}/decide",
        json={"approved": False, "version": collision.version},
    ).json() == {"resolved": True, "approval_id": collision.id}
    assert desktop.get(url + "&record_id=" + next_item.id).json()[0]["status"] == "pending"
    assert not (desktop.app.state.ua_runtime.settings.workspace / "a").exists()


def test_approval_write_failure_never_confirms_memory_via_control_header(
    desktop: TestClient,
) -> None:
    headers = {"x-ua-control-token": CONTROL}
    auth = desktop.app.state.ua_runtime.authorization
    item = desktop.portal.call(
        auth.request_approval,
        ApprovalRequest(
            session_id="isolated",
            tool_call_id="c1",
            tool="shell",
            danger=DangerLevel.EXEC,
            reason="test",
        ),
    )
    with patch(
        "universal_agent.security.service.atomic_write_text", side_effect=OSError("private-failure")
    ):
        response = desktop.post(
            f"/authz/approvals/{item.id}/decide", headers=headers, json={"approved": True}
        )
    assert response.status_code == 503 and "private-failure" not in response.text
    assert not auth.access_available and not auth.pending_resumes()
    for url in ("/authz", "/authz/approvals?product=true", f"/authz/approvals?record_id={item.id}"):
        checked = desktop.get(url, headers=headers)
        assert checked.status_code == 503 and "approved" not in checked.text


def test_two_devices_share_owner_and_logout_or_revoke_independently(desktop: TestClient) -> None:
    first = _desktop(desktop)
    created = desktop.post("/sessions", json={"title": "同一身份", "personal": True})
    assert created.status_code == 200
    peer = TestClient(desktop.app, client=LOCAL)
    second = _pair(desktop, peer)
    assert second["owner_id"] == first["owner_id"]
    assert second["device"]["id"] != first["device"]["id"]
    assert peer.get("/sessions").json()[0]["session_id"] == created.json()["session_id"]
    listing = desktop.get("/api/auth/devices")
    assert len(listing.json()["devices"]) == 2
    assert "credential_digest" not in listing.text
    assert (
        peer.post("/sessions", json={}, headers={"origin": "https://example.invalid"}).status_code
        == 403
    )
    assert peer.get(SESSION).status_code == 200
    ticket = peer.post("/api/auth/pair-codes").json()["code"]
    revoke = f"/api/auth/devices/{second['device']['id']}/revoke"
    assert desktop.post(revoke).status_code == 204
    assert peer.get(SESSION).status_code == 403
    assert peer.get("/sessions").status_code == 403
    assert peer.post(SESSION, json={"code": ticket, "device_name": "无效邀请"}).status_code == 403
    assert desktop.get(SESSION).status_code == 200
    original = desktop.cookies["ua_admin"]
    assert desktop.delete(SESSION).status_code == 204
    assert "ua_admin" not in desktop.cookies
    assert desktop.delete(SESSION).status_code == 204
    assert desktop.get("/sessions", headers={"cookie": f"ua_admin={original}"}).status_code == 403


def test_live_terminal_revoke_closes_idle_socket_and_releases_session(
    desktop: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = threading.Event()

    class Terminal:
        shell = "fixture"

        def read(self) -> bytes:
            closed.wait(4)
            return b""

        def close(self) -> None:
            closed.set()

    monkeypatch.setattr(routes_terminal, "_open_terminal_session", lambda *_: Terminal())
    _desktop(desktop)
    peer = TestClient(desktop.app, client=LOCAL)
    info = _pair(desktop, peer)
    # Keep the WS and revocation on the lifespan loop, with different device cookies.
    with desktop.websocket_connect(
        "/terminal/stream", headers={"cookie": f"ua_admin={peer.cookies['ua_admin']}"}
    ) as ws:
        assert ws.receive_json()["type"] == "ready"
        assert desktop.post(f"/api/auth/devices/{info['device']['id']}/revoke").status_code == 204
        assert closed.wait(2)
        assert ws.receive() == {"type": "websocket.close", "code": 4403}
    assert routes_terminal.active_terminal_sessions() == 0
    with pytest.raises(WebSocketDisconnect) as exc, peer.websocket_connect("/terminal/stream"):
        pytest.fail("revoked socket accepted")
    assert exc.value.code == 4403


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("path", ["/notices", "/notifications/stream"])
async def test_live_notice_sse_revocation_stops_idle_and_active_delivery(
    tmp_path: Path, active: bool, path: str
) -> None:
    runtime = await _build(tmp_path)
    app = create_app(runtime.settings, runtime=runtime, control_token=CONTROL)
    async with app.router.lifespan_context(app):
        auth = runtime.authorization
        # Construct a legacy record before owner initialization; new sessions
        # created after pairing are already bound by Runtime.new_session.
        sid = (await runtime.new_session(title="owned")).meta.session_id
        owner, _ = await auth.pair_device("电脑")
        peer, credential = await auth.pair_device("手机")
        await auth.bind_created(session_id=sid)

        async def publish(text: str, session: str | None) -> None:
            if path == "/notices":
                payload = {"message": text}
                if session:
                    payload["session_id"] = session
                await runtime.notice_bus.emit("agent/notice", payload)
            else:
                created = await runtime.notifications.raise_notice(
                    NoticeRequest(
                        source=NoticeSource.TASK,
                        type=NoticeType.TASK_COMPLETED,
                        title=text,
                        body=text,
                        session_id=session,
                        discriminator=text,
                        channels=["inapp"],
                    )
                )
                assert created is not None

        frames: list[dict[str, Any]] = []
        started = asyncio.Event()
        received = asyncio.Event()
        disconnected = asyncio.Event()

        async def receive() -> dict[str, Any]:
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            frames.append(message)
            if message["type"] == "http.response.start":
                started.set()
            elif b"before-revoke" in message.get("body", b""):
                received.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "query_string": b"",
            "client": LOCAL,
            "headers": [(b"host", b"localhost"), (b"cookie", f"ua_admin={credential}".encode())],
        }
        stream = asyncio.create_task(app(scope, receive, send))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            assert frames[0]["status"] == 200
            await publish("not-visible-unbound", "unbound")
            await publish("not-visible-no-owner", None)
            await publish("before-revoke", sid)
            await asyncio.wait_for(received.wait(), timeout=2)
            assert not any(b"not-visible" in frame.get("body", b"") for frame in frames)
            assert not any(b"note_id" in frame.get("body", b"") for frame in frames)
            assert await auth.revoke_device(peer.id, actor=owner.id)
            if active:
                await publish("after-revoke", sid)
            await asyncio.wait_for(stream, timeout=2)
            assert not any(b"after-revoke" in frame.get("body", b"") for frame in frames)
            assert frames[-1].get("more_body") is False
        finally:
            disconnected.set()
            if not stream.done():
                stream.cancel()
                await asyncio.gather(stream, return_exceptions=True)


def test_mixed_control_header_cannot_confirm_cookie_only_logout(desktop: TestClient) -> None:
    _desktop(desktop)
    mixed = desktop.delete(SESSION, headers={"x-ua-control-token": CONTROL})
    assert mixed.status_code == 403
    assert mixed.json()["detail"]["code"] == "DEVICE_SESSION_REQUIRED"
    assert "set-cookie" not in mixed.headers
    assert desktop.get(SESSION).status_code == 200
    assert desktop.delete(SESSION).status_code == 204
    assert desktop.get(SESSION).status_code == 403


@pytest.mark.parametrize("operation", ["revoke", "logout", "pair"])
def test_storage_failure_is_unavailable_not_success_or_expired(
    desktop: TestClient, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    from universal_agent.security import service

    _desktop(desktop)
    peer = TestClient(desktop.app, client=LOCAL)
    info = _pair(desktop, peer)
    ticket = desktop.post("/api/auth/pair-codes").json()["code"]
    original = service.atomic_write_text

    def fail(path: Path, *args: Any, **kwargs: Any) -> None:
        if path.name == "authorization.json":
            raise PermissionError("sensitive fixture path must not be disclosed")
        original(path, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(service, "atomic_write_text", fail)
        if operation == "revoke":
            response = desktop.post(f"/api/auth/devices/{info['device']['id']}/revoke")
        elif operation == "logout":
            response = desktop.delete(SESSION)
        else:
            response = peer.post(SESSION, json={"code": ticket, "device_name": "故障测试"})
        assert response.status_code == 503
        assert "sensitive fixture" not in response.text
        assert "set-cookie" not in response.headers
        for client in (desktop, peer):
            denied = client.get("/sessions")
            assert denied.status_code == 503
            assert denied.json()["detail"]["code"] == "AUTH_STORAGE_UNAVAILABLE"


@pytest.mark.parametrize("phase", ["startup", "closing"])
def test_terminal_revocation_does_not_lose_or_double_close_a_slow_handle(
    desktop: TestClient, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    entered = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    calls: list[int] = []

    class Terminal:
        shell = "fixture"

        def read(self) -> bytes:
            closed.wait(5)
            return b""

        def close(self) -> None:
            calls.append(1)
            if phase == "closing":
                entered.set()
                release.wait(4)
            closed.set()

    def create(*_args: Any) -> Terminal:
        if phase == "startup":
            entered.set()
            release.wait(4)
        return Terminal()

    monkeypatch.setattr(routes_terminal, "_open_terminal_session", create)
    _desktop(desktop)
    peer = TestClient(desktop.app, client=LOCAL)
    info = _pair(desktop, peer)
    try:
        with desktop.websocket_connect(
            "/terminal/stream", headers={"cookie": f"ua_admin={peer.cookies['ua_admin']}"}
        ) as ws:
            if phase == "closing":
                assert ws.receive_json()["type"] == "ready"
                ws.send({"type": "websocket.disconnect", "code": 1000})
            assert entered.wait(2)
            assert (
                desktop.post(f"/api/auth/devices/{info['device']['id']}/revoke").status_code == 204
            )
            assert ws.receive() == {"type": "websocket.close", "code": 4403}
            release.set()
            assert closed.wait(2)
    finally:
        release.set()
    assert calls == [1]
    assert routes_terminal.active_terminal_sessions() == 0


def test_live_voice_session_is_closed_on_device_revoke(
    desktop: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from universal_agent.voice.service import VoiceService

    closed = threading.Event()

    class Stream:
        def close(self) -> None:
            closed.set()

    monkeypatch.setattr(VoiceService, "open_asr_stream", lambda _self: Stream())
    _desktop(desktop)
    peer = TestClient(desktop.app, client=LOCAL)
    info = _pair(desktop, peer)
    with desktop.websocket_connect(
        "/voice/stream", headers={"cookie": f"ua_admin={peer.cookies['ua_admin']}"}
    ) as ws:
        assert ws.receive_json()["type"] == "ready"
        assert desktop.post(f"/api/auth/devices/{info['device']['id']}/revoke").status_code == 204
        assert closed.wait(2)
        assert ws.receive() == {"type": "websocket.close", "code": 4403}


@pytest.mark.parametrize("failed_write", [1, 2])
def test_delete_reconciles_without_replaying_or_restoring_removed_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_write: int
) -> None:
    from universal_agent.security import service

    runtime = asyncio.run(_build(tmp_path))
    app = create_app(runtime.settings, runtime=runtime, control_token=CONTROL)
    with TestClient(app, client=LOCAL) as client:
        _desktop(client)
        sid = client.post("/sessions", json={"title": "fixture"}).json()["session_id"]
        payload = {"task_id": "bound", "objective": "report", "name": "task", "session_id": sid}
        assert client.post("/tasks", json=payload).status_code == 200
        original = service.atomic_write_text
        count = 0

        def fail(path: Path, *args: Any, **kwargs: Any) -> None:
            nonlocal count
            if path.name == "authorization.json":
                count += 1
                if count == failed_write:
                    raise PermissionError("private fixture detail")
            original(path, *args, **kwargs)

        with monkeypatch.context() as scoped:
            scoped.setattr(service, "atomic_write_text", fail)
            result = client.delete(f"/sessions/{sid}")
            assert result.status_code == 503
            assert result.json()["detail"]["code"] == "RESOURCE_BINDING_UNCERTAIN"
            assert "private fixture" not in result.text
    rebuilt = asyncio.run(_build(tmp_path))
    with TestClient(
        create_app(rebuilt.settings, runtime=rebuilt, control_token=CONTROL), client=LOCAL
    ) as client:
        _desktop(client)
        assert rebuilt.authorization.deleting_sessions() == ()
        expected = 200 if failed_write == 1 else 404
        assert client.get(f"/sessions/{sid}").status_code == expected
        assert client.get("/tasks/bound").status_code == expected


def test_hidden_session_upload_and_structured_tool_image_keep_their_own_roots(
    tmp_path: Path,
) -> None:
    import io

    from PIL import Image

    from universal_agent.model.types import ImageBlock, ToolResultMessage
    from universal_agent.world.mobile.resources.attachments import AttachmentStore

    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    runtime = asyncio.run(_build(first))
    runtime.add_workspace(second)
    producer = AttachmentStore(runtime.settings.attachments_dir, workspace_root=first)
    buf = io.BytesIO()
    Image.new("RGB", (3, 4), (55, 61, 20)).save(buf, format="PNG")
    source = producer.absolute(producer.save_image(buf.getvalue(), media_type="image/png"))
    project_image = first / "sample.png"
    project_image.write_bytes(buf.getvalue())
    frame = runtime.settings.media_frames_dir / "clip" / "1.png"
    frame.parent.mkdir(parents=True, exist_ok=True)
    frame.write_bytes(buf.getvalue())
    log = asyncio.run(runtime.new_session(cwd=second, title="second", bind_owner=True))
    log.tool_result(
        ToolResultMessage(
            tool_call_id="image",
            content=[
                ImageBlock(media_type="image/jpeg", url=source.as_uri()),
                ImageBlock(media_type="image/png", url=frame.as_uri()),
            ],
        )
    )
    asyncio.run(log.flush(durable=True))
    app = create_app(runtime.settings, runtime=runtime, control_token=CONTROL)
    with TestClient(app, client=LOCAL) as client:
        _desktop(client)
        sid = client.post("/sessions", json={"title": "first"}).json()["session_id"]
        runtime.switch_workspace(second)
        runtime.hide_workspace(first)
        upload = client.post(
            f"/sessions/{sid}/attachments", json={"name": "note.txt", "data_base64": "YWJj"}
        )
        assert upload.status_code == 201
        assert client.get(upload.json()["url"]).content == b"abc"
        assert not (second / "attachments").exists()
        assert client.get(f"/sessions/{sid}/attachments/{source.stem}").status_code == 404
        assert (
            client.get(f"/sessions/{log.meta.session_id}/attachments/{source.stem}").content
            == source.read_bytes()
        )
        params = {"path": source.as_uri(), "session_id": sid}
        assert client.get("/media/file", params=params).status_code == 404
        params["session_id"] = log.meta.session_id
        image = client.get("/media/file", params=params).json()
        assert base64.b64decode(image["dataUrl"].split(",")[1]) == source.read_bytes()
        params = {"path": frame.as_uri()}
        assert client.get("/media/file", params=params).status_code == 404
        params["session_id"] = sid
        assert client.get("/media/file", params=params).status_code == 404
        params["session_id"] = log.meta.session_id
        image = client.get("/media/file", params=params).json()
        assert base64.b64decode(image["dataUrl"].split(",")[1]) == frame.read_bytes()
        params = {"path": project_image.name, "session_id": sid}
        image = client.get("/media/file", params=params).json()
        assert base64.b64decode(image["dataUrl"].split(",")[1]) == project_image.read_bytes()


def test_pending_delete_requires_evidence_and_never_replays(tmp_path: Path) -> None:
    from universal_agent.session.store import META_FILE

    runtime = asyncio.run(_build(tmp_path))
    with TestClient(
        create_app(runtime.settings, runtime=runtime, control_token=CONTROL), client=LOCAL
    ) as client:
        _desktop(client)
        sid = client.post("/sessions", json={"title": "pending"}).json()["session_id"]
        client.portal.call(runtime.authorization.begin_session_delete, sid)
        assert client.get(f"/sessions/{sid}").status_code == 404
    path = runtime.settings.session_dir / sid / META_FILE
    original = path.read_bytes()
    path.unlink()
    pending = asyncio.run(_build(tmp_path))
    with TestClient(
        create_app(pending.settings, runtime=pending, control_token=CONTROL), client=LOCAL
    ) as client:
        _desktop(client)
        assert pending.authorization.deleting_sessions() == (sid,)
        assert client.get(f"/sessions/{sid}").status_code == 404
        denied = client.delete(f"/sessions/{sid}", headers={"x-ua-control-token": CONTROL})
        assert denied.status_code == 503
        assert path.parent.is_dir()
    path.write_bytes(original)
    recovered = asyncio.run(_build(tmp_path))
    with TestClient(
        create_app(recovered.settings, runtime=recovered, control_token=CONTROL), client=LOCAL
    ) as client:
        _desktop(client)
        assert recovered.authorization.deleting_sessions() == ()
        assert client.get(f"/sessions/{sid}").status_code == 200
        assert path.read_bytes() == original


def test_storage_failure_also_blocks_local_session_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = asyncio.run(_build(tmp_path))
    with TestClient(
        create_app(runtime.settings, runtime=runtime, control_token=CONTROL), client=LOCAL
    ) as client:
        _desktop(client)
        sid = client.post("/sessions", json={"title": "stay"}).json()["session_id"]
        with monkeypatch.context() as scoped:
            scoped.setattr(runtime.authorization, "_access_unavailable", True)
            response = client.delete(f"/sessions/{sid}", headers={"x-ua-control-token": CONTROL})
            assert response.status_code == 503
        assert client.get(f"/sessions/{sid}").status_code == 200


def test_user_heartbeat_mirror_visible_to_paired_device(desktop: TestClient) -> None:
    _desktop(desktop)
    created = desktop.post("/heartbeat/tasks", json={"title": "fixture", "objective": "report"})
    assert created.status_code == 201
    tasks = desktop.get("/tasks").json()["tasks"]
    assert len(tasks) == 1
    assert desktop.get(f"/task-views/{tasks[0]['id']}").status_code == 200
    heartbeat_id = created.json()["task"]["task_id"]
    assert tasks[0]["links"]["heartbeat_task_id"] == heartbeat_id
    path = f"/heartbeat/tasks/{heartbeat_id}"
    assert desktop.get(path).status_code == 200
    assert desktop.get("/heartbeat/status").json()["tasks"]["active"] == 1
    mirror = f"/tasks/{tasks[0]['id']}"
    assert desktop.post(path + "/pause").json()["status"] == "paused"
    assert desktop.get(mirror).json()["task"]["status"] == "paused"
    assert desktop.post(path + "/resume").json()["status"] == "active"
    assert desktop.get(mirror).json()["task"]["status"] == "active"
    assert desktop.post(path + "/cancel").json()["status"] == "cancelled"
    assert desktop.get(mirror).json()["task"]["status"] == "cancelled"


@pytest.mark.parametrize("phase", ["link", "binding"])
def test_heartbeat_partial_registration_stays_paused_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    from unittest.mock import AsyncMock, Mock

    from universal_agent.security.service import BindingUnavailable

    runtime = asyncio.run(_build(tmp_path))
    app = create_app(runtime.settings, runtime=runtime, control_token=CONTROL)
    with TestClient(app, client=LOCAL) as client:
        _desktop(client)
        with monkeypatch.context() as scoped:
            if phase == "link":
                scoped.setattr(
                    runtime.unified_tasks, "ensure_heartbeat_link", Mock(side_effect=OSError)
                )
            else:
                scoped.setattr(
                    runtime.authorization, "bind_created", AsyncMock(side_effect=BindingUnavailable)
                )
            result = client.post(
                "/heartbeat/tasks", json={"title": "partial", "objective": "fixture"}
            )
        assert result.status_code == 503
        assert result.json()["detail"]["code"] == "RESOURCE_BINDING_UNCERTAIN"
        assert client.get("/tasks").json()["tasks"] == []
        assert client.get("/heartbeat/tasks").json() == []
    rebuilt = asyncio.run(_build(tmp_path))
    with TestClient(
        create_app(rebuilt.settings, runtime=rebuilt, control_token=CONTROL), client=LOCAL
    ) as client:
        _desktop(client)
        assert client.get("/tasks").json()["tasks"] == []
        assert client.get("/heartbeat/tasks").json() == []
        headers = {"x-ua-control-token": CONTROL}
        (heartbeat,) = client.get("/heartbeat/tasks", headers=headers).json()
        (mirror,) = client.get("/tasks", headers=headers).json()["tasks"]
        assert heartbeat["status"] == mirror["status"] == "paused"
        assert mirror["id"] == "u-" + heartbeat["task"]["task_id"]


def test_heartbeat_mirror_failure_pauses_only_the_new_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = asyncio.run(_build(tmp_path))
    app = create_app(runtime.settings, runtime=runtime, control_token=CONTROL)
    with TestClient(app, client=LOCAL) as client:
        _desktop(client)
        assert (
            client.post(
                "/heartbeat/tasks", json={"title": "kept", "objective": "fixture"}
            ).status_code
            == 201
        )

        def unavailable(*args: Any, **kwargs: Any) -> None:
            raise OSError("private mirror failure")

        monkeypatch.setattr(runtime.unified_tasks, "ensure_triggered", unavailable)
        result = client.post("/heartbeat/tasks", json={"title": "pending", "objective": "fixture"})
        assert result.status_code == 503
        assert result.json()["detail"]["code"] == "RESOURCE_BINDING_UNCERTAIN"
        assert "private mirror" not in result.text
        assert [row["task"]["title"] for row in client.get("/heartbeat/tasks").json()] == ["kept"]
        rows = client.get("/heartbeat/tasks", headers={"x-ua-control-token": CONTROL}).json()
        assert {row["task"]["title"]: row["status"] for row in rows} == {
            "kept": "active",
            "pending": "paused",
        }


@pytest.mark.parametrize("error,status", [(FileNotFoundError, 404), (PermissionError, 503)])
def test_preview_read_error_has_a_safe_receipt(
    desktop: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: type[OSError],
    status: int,
) -> None:
    _desktop(desktop)
    image = tmp_path / "样例.png"
    image.write_bytes(b"fixture")
    original = Path.open

    def broken(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == image:
            raise error("private fixture detail")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", broken)
    for endpoint in ("/workspace/file", "/media/file"):
        response = desktop.get(endpoint, params={"path": image.name})
        assert response.status_code == status
        assert "private fixture" not in response.text


def test_unbound_heartbeat_cannot_be_read_or_controlled_by_device(tmp_path: Path) -> None:
    runtime = asyncio.run(_build(tmp_path))
    app = create_app(runtime.settings, runtime=runtime, control_token=CONTROL)
    with TestClient(app, client=LOCAL) as client:

        async def create_legacy() -> str:
            return (
                await runtime.heartbeat.create_task(title="legacy", objective="fixture")
            ).task_id

        legacy_id = client.portal.call(create_legacy)
        _desktop(client)
        path = f"/heartbeat/tasks/{legacy_id}"
        assert client.get("/heartbeat/tasks").json() == []
        assert client.get("/heartbeat/status").json()["tasks"]["active"] == 0
        assert client.get(path).status_code == 404
        assert client.patch(path, json={"title": "changed"}).status_code == 404
        assert client.post(path + "/pause").status_code == 404
        item = client.get(path, headers={"x-ua-control-token": CONTROL}).json()
        assert item["status"] == "active"
        assert item["task"]["title"] == "legacy"


REMOTE = ("192.0.2.23", 50401)


def test_remote_device_management_and_future_routes_are_default_denied(desktop: TestClient) -> None:
    local = _desktop(desktop)
    assert local["capabilities"]["device_management"] is True
    peer = TestClient(desktop.app, client=REMOTE)
    paired = _pair(desktop, peer)
    identity = peer.get(SESSION)
    assert identity.status_code == 200
    assert identity.json()["capabilities"]["device_management"] is False
    assert paired["owner_id"] == local["owner_id"]
    called = []

    def future_admin() -> dict[str, str]:
        called.append(True)
        return {"state": "not public"}

    desktop.app.add_api_route("/future-admin-probe", future_admin, methods=["GET", "POST"])
    forbidden = [
        ("POST", "/api/auth/pair-codes"),
        ("GET", "/api/auth/devices"),
        ("POST", f"/api/auth/devices/{local['device']['id']}/revoke"),
        ("GET", "/settings"),
        ("PATCH", "/settings"),
        ("GET", "/future-admin-probe"),
        ("POST", "/future-admin-probe"),
    ]
    for method, path in forbidden:
        response = peer.request(
            method, path, headers={"host": "localhost", "x-forwarded-for": "127.0.0.1"}
        )
        assert response.status_code == 403, (method, path, response.text)
        assert response.json()["detail"]["code"] == "DEVICE_OPERATION_FORBIDDEN"
    assert called == []
    assert desktop.get("/future-admin-probe").status_code == 200
    assert called == [True]
    assert desktop.get("/api/auth/devices").status_code == 200
    assert desktop.post("/api/auth/pair-codes").status_code == 200
    # A mixed control header is never allowed to upgrade the remote cookie.
    mixed = peer.get(SESSION, headers={"x-ua-control-token": CONTROL})
    assert mixed.status_code == 403
    assert mixed.json()["detail"]["code"] == "LOCAL_LOOPBACK_ONLY"
    assert desktop.get(SESSION).status_code == 200


def test_remote_history_keeps_binding_and_rejects_not_yet_admitted_writes(
    desktop: TestClient,
) -> None:
    runtime = desktop.app.state.ua_runtime  # type: ignore[attr-defined]
    assert desktop.portal is not None
    hidden = desktop.portal.call(lambda: runtime.new_session(title="unbound")).meta.session_id
    _desktop(desktop)
    sid = desktop.post("/sessions", json={"title": "bound history", "personal": True}).json()[
        "session_id"
    ]
    peer = TestClient(desktop.app, client=REMOTE)
    _pair(desktop, peer)
    assert [row["session_id"] for row in peer.get("/sessions").json()] == [sid]
    for path in (
        f"/sessions/{sid}",
        f"/sessions/{sid}/status",
        f"/sessions/{sid}/events",
        f"/sessions/{sid}/recovery",
        "/task-views",
        "/notifications",
        "/settings/effective",
    ):
        assert peer.get(path).status_code == 200, path
    for path in (f"/sessions/{hidden}", f"/sessions/{hidden}/events", f"/task-views/goal:{hidden}"):
        assert peer.get(path).status_code == 404, path
    assert peer.get("/sessions", params={"session_id": hidden}).status_code == 404
    for method, path, payload in (
        ("POST", "/sessions", {"title": "not admitted"}),
        ("POST", f"/sessions/{sid}/messages", {"text": "forbidden message"}),
        ("POST", f"/sessions/{sid}/stream", {"text": "forbidden message"}),
        ("DELETE", f"/sessions/{sid}", None),
        (
            "POST",
            "/tasks",
            {
                "task_id": "not-admitted",
                "name": "not admitted",
                "objective": "never execute",
                "session_id": sid,
            },
        ),
    ):
        response = peer.request(method, path, json=payload)
        assert response.status_code == 403, (path, response.text)
        assert response.json()["detail"]["code"] == "DEVICE_OPERATION_FORBIDDEN"
    assert "forbidden message" not in desktop.get(f"/sessions/{sid}").text
    assert runtime.unified_tasks.get("not-admitted") is None
    assert peer.delete(SESSION).status_code == 204
    assert "ua_admin" not in peer.cookies
    assert peer.get("/sessions").status_code == 403
    assert desktop.get(SESSION).status_code == 200


def test_remote_identity_scope_and_revocation_survive_runtime_restart(tmp_path: Path) -> None:
    runtime = asyncio.run(_build(tmp_path))
    app = create_app(runtime.settings, runtime=runtime, control_token=CONTROL)
    with TestClient(app, client=LOCAL) as local:
        owner = _desktop(local)
        sid = local.post("/sessions", json={"title": "restart history"}).json()["session_id"]
        peer = TestClient(app, client=REMOTE)
        paired = _pair(local, peer)
        credential = peer.cookies["ua_admin"]
    rebuilt = asyncio.run(_build(tmp_path))
    app = create_app(rebuilt.settings, runtime=rebuilt, control_token=CONTROL)
    with TestClient(app, client=LOCAL) as local:
        assert _desktop(local)["owner_id"] == owner["owner_id"]
        peer = TestClient(app, client=REMOTE)
        peer.cookies.set("ua_admin", credential)
        identity = peer.get(SESSION)
        assert identity.status_code == 200
        assert identity.json()["device"]["id"] == paired["device"]["id"]
        assert identity.json()["capabilities"]["device_management"] is False
        assert [row["session_id"] for row in peer.get("/sessions").json()] == [sid]
        assert peer.get("/api/auth/devices").status_code == 403
        assert local.post(f"/api/auth/devices/{paired['device']['id']}/revoke").status_code == 204
        assert peer.get(SESSION).status_code == 403
    rebuilt = asyncio.run(_build(tmp_path))
    with TestClient(
        create_app(rebuilt.settings, runtime=rebuilt, control_token=CONTROL), client=REMOTE
    ) as peer:
        peer.cookies.set("ua_admin", credential)
        assert peer.get(SESSION).status_code == 403
        assert peer.get("/sessions").status_code == 403


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
def test_remote_device_cannot_bypass_operation_gate_via_builtin_routes(
    desktop: TestClient, path: str
) -> None:
    _desktop(desktop)
    peer = TestClient(desktop.app, client=REMOTE, raise_server_exceptions=False)
    _pair(desktop, peer)
    response = peer.get(path)
    assert response.status_code == 403, (path, response.text[:300])
    assert response.json()["detail"]["code"] == "DEVICE_OPERATION_FORBIDDEN"
    assert response.headers["cache-control"] == "no-store"
    if path != "/openapi.json":
        # Local built-in docs retain their original behavior; do not replace them
        # with a public exception or disable docs to make the remote test pass.
        assert desktop.get(path).status_code == 200


@pytest.mark.parametrize("nested", [False, True])
def test_remote_device_cannot_bypass_operation_gate_via_plain_routes(
    desktop: TestClient, nested: bool
) -> None:
    _desktop(desktop)
    peer = TestClient(desktop.app, client=REMOTE)
    _pair(desktop, peer)
    called: list[str] = []

    async def plain_http(request: Any) -> JSONResponse:
        called.append("http")
        return JSONResponse({"state": "local only"})

    async def plain_socket(websocket: Any) -> None:
        called.append("socket")
        await websocket.accept()
        await websocket.close()

    router = APIRouter() if nested else desktop.app.router
    router.add_route("/future-plain-entry", plain_http, methods=["GET", "POST"])
    router.add_websocket_route("/future-plain-socket", plain_socket)
    prefix = "/nested" if nested else ""
    if nested:
        desktop.app.include_router(router, prefix=prefix)
    for method in ("GET", "POST", "HEAD"):
        response = peer.request(method, prefix + "/future-plain-entry")
        assert response.status_code == 403
        if method != "HEAD":
            assert response.json()["detail"]["code"] == "DEVICE_OPERATION_FORBIDDEN"
    with pytest.raises(WebSocketDisconnect) as denied:
        with peer.websocket_connect(prefix + "/future-plain-socket"):
            pass
    assert denied.value.code == 4403
    assert called == []
    assert desktop.get(prefix + "/future-plain-entry").status_code == 200
    with desktop.websocket_connect(prefix + "/future-plain-socket"):
        pass
    assert called == ["http", "socket"]
