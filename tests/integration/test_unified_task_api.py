"""TASK-07 对外任务管理接口与 Runtime 接线的进程内端到端测试。

用 httpx.ASGITransport 直接驱动 FastAPI（不启真实端口），FakeLlm 不参与任何
模型调用：这里验证的是用户/设备侧接口与统一任务服务的真实装配，不验证模型行为。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.loop import Agent
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.kernel.errors import SessionError
from universal_agent.kernel.execution import ToolExecution
from universal_agent.kernel.task import TaskActor
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.model.types import ToolResultMessage
from universal_agent.security.contracts import ResumeStatus
from universal_agent.security.permission import ApprovalRequest, DangerLevel, PermissionMode
from universal_agent.session.events import SessionEventType, TurnEndReason
from universal_agent.task.service import TaskManagementError, current_step_failure

START = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
SELECTION = ModelSelection(provider="fake", model="m")


def _settings(tmp_path: Path, *, workspace: Path | None = None) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=workspace or tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
        scheduler_poll_s=3600.0,
        event_poll_s=3600.0,
    )


@asynccontextmanager
async def _client(tmp_path: Path, *, workspace: Path | None = None, fake: FakeLlm | None = None):
    config = _settings(tmp_path, workspace=workspace)
    registry = LlmRegistry()
    registry.register(fake or FakeLlm([]), name="fake", make_default=SELECTION)
    clock = _ManualClock()
    rt = await Runtime.create(config, llm=registry, clock=clock)
    app = create_app(config, runtime=rt)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=10
        ) as client:
            assert (await client.get("/tasks")).status_code == 403
            paired = await client.get(
                "/api/admin/session", headers={"x-ua-control-token": app.state.admin_token}
            )
            assert paired.status_code == 200
            yield client, rt


class _ManualClock:
    def __init__(self) -> None:
        self._now = START
        self._monotonic = 1000.0

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic


async def test_unified_task_api_full_management_flow(tmp_path: Path) -> None:
    async with _client(tmp_path) as (client, rt):
        assert {"task_manage", "task_plan"} <= set(rt.tools.names)

        assert (await client.get("/tasks")).json() == {"tasks": []}
        created = await client.post(
            "/tasks",
            json={
                "task_id": "api-task",
                "name": "接口任务",
                "objective": "交付报告文件",
                "category": "multi_step",
                "conditions": [{"kind": "file_exists", "path": "report.md"}],
            },
        )
        assert created.status_code == 200
        assert created.json()["task"]["brief"]["acceptance"][0]["path"] == "report.md"
        assert created.json()["task"]["brief"]["acceptance"][0]["kind"] == "file_exists"
        assert created.json()["task"]["source"] == "user"

        plan = await client.post(
            "/tasks/api-task/plan",
            json={
                "mode": "dag",
                "steps": [
                    {"id": "a", "title": "收集材料"},
                    {"id": "b", "title": "写报告", "depends_on": ["a"]},
                ],
            },
        )
        assert plan.status_code == 200
        ready = await client.get("/tasks/api-task/ready")
        assert [step["id"] for step in ready.json()["steps"]] == ["a"]

        amended = await client.patch(
            "/tasks/api-task/brief",
            json={
                "objective": "改为交付汇总表",
                "expected_revision": plan.json()["task"]["revision"],
            },
        )
        assert amended.status_code == 200
        assert amended.json()["task"]["plan"]["invalidated"] is True
        assert (await client.get("/tasks/api-task/ready")).json()["steps"] == []

        paused = await client.post("/tasks/api-task/control/pause", json={"reason": "等待确认"})
        assert paused.json()["task"]["status"] == "paused"
        resumed = await client.post("/tasks/api-task/control/resume", json={})
        assert resumed.json()["task"]["status"] == "active"

        autonomy = await client.post(
            "/tasks/api-task/autonomy",
            json={"enabled": True, "direction": "持续检查报告", "max_rounds": 3},
        )
        assert autonomy.json()["task"]["autonomy"]["enabled"] is True
        disabled = await client.post("/tasks/api-task/autonomy", json={"enabled": False})
        assert disabled.json()["task"]["autonomy"]["enabled"] is False

        verified = await client.post(
            "/tasks/api-task/verify", json={"verified": True, "reason": "文件核验通过"}
        )
        assert verified.json()["task"]["status"] == "completed"
        archived = await client.post("/tasks/api-task/control/archive", json={})
        assert archived.json()["task"]["status"] == "archived"

        history = await client.get("/tasks/api-task/history")
        actions = [entry["action"] for entry in history.json()["history"]]
        assert {
            "create",
            "set_plan",
            "amend_brief",
            "pause",
            "resume",
            "complete",
            "archive",
        } <= set(actions)


async def test_unified_task_api_rejects_non_loopback_write(tmp_path: Path) -> None:
    config = _settings(tmp_path)
    registry = LlmRegistry()
    registry.register(FakeLlm([]), name="fake", make_default=SELECTION)
    rt = await Runtime.create(config, llm=registry, clock=_ManualClock())
    app = create_app(config, runtime=rt)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("8.8.8.8", 12345))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=10
        ) as client:
            response = await client.post(
                "/tasks", json={"task_id": "x", "name": "x", "objective": "x"}
            )
            assert response.status_code != 200


async def test_unified_task_store_restarts_with_same_projection(tmp_path: Path) -> None:
    """进程重启后 API 查询到同一投影，不重复创建任务。"""
    async with _client(tmp_path) as (client, _rt):
        created = await client.post(
            "/tasks",
            json={"task_id": "persist", "name": "持久化", "objective": "重启后可读"},
        )
        assert created.status_code == 200

    async with _client(tmp_path) as (client, _rt):
        tasks = (await client.get("/tasks")).json()["tasks"]
        assert [task["id"] for task in tasks] == ["persist"]
        assert tasks[0]["status"] == "active"


async def test_task_views_distinguish_restart_failure_and_replaced_plan(tmp_path: Path) -> None:
    plan = {"steps": [{"id": "step", "title": "执行检查"}]}
    async with _client(tmp_path) as (client, rt):
        for tid in ("interrupted", "failed"):
            created = await client.post(
                "/tasks", json={"task_id": tid, "name": tid, "objective": "检查"}
            )
            assert created.status_code == 200
            assert (await client.post(f"/tasks/{tid}/plan", json=plan)).status_code == 200
            rt.unified_tasks.start_step(tid, "step")
        # 相同错误文案不是系统重启的证据。
        rt.unified_tasks.fail_step("failed", "step", "interrupted: result unknown, no blind retry")

    async with _client(tmp_path) as (client, _rt):
        page = (await client.get("/task-views?status=blocked")).json()
        assert page["errors"] == 0
        rows = {row["task_id"]: row for row in page["items"]}
        assert set(rows) == {"interrupted", "failed"}
        assert rows["interrupted"]["task_status"] == "needs_repair"
        assert "结果未知" in rows["interrupted"]["reason"]
        assert rows["failed"]["task_status"] == "blocked"
        assert "执行失败" in rows["failed"]["reason"]
        for tid, row in rows.items():
            assert row["goal_id"] is None and row["verification_state"] is None
            assert row["blocker"] == "步骤 step"
            assert row["actions"]["pause"] and not row["actions"]["resume"]
            assert not row["actions"]["confirm"]
            assert (await client.get(f"/task-views/{tid}")).json() == {**row, "recovery": None}
        history = (await client.get("/tasks/interrupted/history")).json()["history"]
        assert [e["actor"] for e in history if e["action"] == "recover"] == ["system"]
        assert (await client.post("/tasks/failed/plan", json=plan)).status_code == 200
        replaced = (await client.get("/task-views/failed")).json()
        assert replaced["blocker"] is None and replaced["reason"] is None
        assert (await client.post("/tasks/failed/control/pause", json={})).status_code == 200
        paused = (await client.get("/task-views/failed")).json()
        assert paused["actions"]["resume"] and not paused["actions"]["pause"]


async def test_task_views_scope_approval_and_verification_to_task(tmp_path: Path) -> None:
    async with _client(tmp_path) as (client, rt):
        sid = (await client.post("/sessions", json={"title": "共享会话"})).json()["session_id"]
        for tid in ("first", "second"):
            created = await client.post(
                "/tasks", json={"task_id": tid, "name": tid, "objective": tid, "session_id": sid}
            )
            assert created.status_code == 200
        for tid, expiry in (("first", None), ("second", START)):
            await rt.authorization.request_approval(
                ApprovalRequest(
                    session_id=sid,
                    tool_call_id=tid,
                    tool="write_file",
                    danger=DangerLevel.WRITE,
                    reason="test",
                ),
                task_id=tid,
                expires_at=expiry,
            )
        rows = {row["task_id"]: row for row in (await client.get("/task-views")).json()["items"]}
        assert rows["first"]["pending_approvals"] == 1
        assert rows["second"]["pending_approvals"] == 0
        plan = {"mode": "dag", "steps": [{"id": tid, "title": tid} for tid in ("a", "b", "c")]}
        assert (await client.post("/tasks/first/plan", json=plan)).status_code == 200
        rt.unified_tasks.start_step("first", "a")
        rt.unified_tasks.fail_step("first", "a", "interrupted: result unknown, no blind retry")
        rt.unified_tasks.start_step("first", "b")
        assert rt.unified_tasks.recover_interrupted() == 1
        mixed = (await client.get("/task-views/first")).json()
        assert mixed["blocker"] == "步骤 b" and mixed["task_status"] == "needs_repair"
        assert mixed["pending_approvals"] == 1
        rt.unified_tasks.fail_step("first", "b", "确切失败")
        assert (await client.get("/task-views/first")).json()["task_status"] == "blocked"
        verified = await client.post(
            "/tasks/second/verify", json={"verified": True, "reason": "人工检查"}
        )
        assert verified.status_code == 200
        done = (await client.get("/task-views/second")).json()
        assert done["status"] == "completed" and done["verification"] == "verified"
        assert done["verification_source"] == "user" and done["verification_reason"] == "人工检查"
        assert done["pending_approvals"] == 0 and not done["actions"]["cancel"]
        assert (await client.get("/task-views/first")).json()["verification"] == "unknown"


async def test_task_views_page_reads_authorized_primary_outside_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("universal_agent.interfaces.api.routes_tasks._MAX_TASK_SCAN", 0)
    async with _client(tmp_path) as (client, rt):
        sid = (await client.post("/sessions", json={"title": "窗外"})).json()["session_id"]
        for tid in ("a", "b"):
            created = await client.post(
                "/tasks", json={"task_id": tid, "name": tid, "objective": tid, "session_id": sid}
            )
            assert created.status_code == 200
        log = await rt.open_session(sid)
        log.turn_start(1, task_id="a")
        await log.flush()
        page = (await client.get("/task-views")).json()
        assert page["truncated"] and not page["errors"]
        rows = {row["task_id"]: row for row in page["items"]}
        assert rows["a"]["open_turn"] == rows["a"]["round_no"] == 1
        assert rows["b"]["open_turn"] is None and rows["b"]["rounds_started"] == 0
        assert "execution_trace" not in rows["a"] and "execution_trace" not in rows["b"]
        assert (await client.get("/task-views/a")).json() == {
            **rows["a"],
            "recovery": None,
            "execution_trace": {
                "task_id": "a",
                "session_id": sid,
                "truncated": False,
                "turns": [{"turn": 1, "end_reason": None, "tools": []}],
            },
        }
        assert (await client.get("/task-views/b")).json()["execution_trace"]["turns"] == []
        assert "execution_trace" not in (await client.get(f"/task-views/{sid}")).json()
        assert rt.change_journal is not None
        with (
            patch.object(
                rt, "open_session", side_effect=SessionError("private-log-payload")
            ) as read,
            patch.object(rt.change_journal, "get", wraps=rt.change_journal.get) as lookup,
        ):
            failed = await client.get("/task-views/a")
            assert failed.status_code == 503
            assert failed.json() == {"detail": "主会话记录暂时不可读，请稍后重试"}
            assert "private-log-payload" not in failed.text and "execution_trace" not in failed.text
            read.assert_awaited_once_with(sid)
            lookup.assert_not_called()
        for bad in ({"turn": True}, {}):
            log.append(SessionEventType.TURN_START, {**bad, "task_id": "b"})
            await log.flush()
            detail = (await client.get("/task-views/a")).json()
            assert detail["open_turn"] is None and not detail["running"]
            assert detail["round_no"] == 1 and detail["rounds_started"] == 1


async def test_old_recovery_without_positions_after_direct_approval(tmp_path: Path) -> None:
    async with _client(tmp_path) as (client, rt):
        service = rt.unified_tasks
        for approved in (True, False):
            tid = f"approval-{approved}"
            created = await client.post(
                "/tasks", json={"task_id": tid, "name": tid, "objective": tid}
            )
            assert created.status_code == 200
            plan = {"steps": [{"id": "node:1", "title": "等待授权"}]}
            assert (await client.post(f"/tasks/{tid}/plan", json=plan)).status_code == 200
            assert service.mark_step_awaiting_approval(tid, tid) == "node:1"
            assert service.release_step_approval(tid, approved=approved) == (tid, "node:1")
            assert service.recover_interrupted() == int(approved)
            task = service.get(tid)
            assert task is not None
            legacy = task.model_copy(
                update={
                    "history": tuple(
                        e.model_copy(update={"detail": ""}) if e.action == "recover" else e
                        for e in task.history
                    )
                }
            )
            failure = current_step_failure(legacy)
            if approved:
                assert failure is not None and failure[0].id == "node:1" and failure[1]
            else:
                assert failure is None


async def test_missing_task_session_does_not_persist_or_reserve_id(tmp_path: Path) -> None:
    payload = {
        "task_id": "missing-owner",
        "name": "会话校验",
        "objective": "校验失败不得留下可执行任务",
        "session_id": "missing-session",
    }
    async with _client(tmp_path) as (client, rt):
        response = await client.post("/tasks", json=payload)
        assert response.status_code == 404
        assert rt.unified_tasks.get(payload["task_id"]) is None

    # Recreate the real store, rather than trusting only its in-memory projection.
    async with _client(tmp_path) as (client, rt):
        assert rt.unified_tasks.get(payload["task_id"]) is None
        log = await rt.new_session(title="有效归属")
        payload["session_id"] = str(log.session_id)
        created = await client.post("/tasks", json=payload)
        assert created.status_code == 200
        task = created.json()["task"]
        assert task["links"]["workspace"] == str(tmp_path)
        assert task["links"]["primary_session_id"] == str(log.session_id)
        assert [item.id for item in rt.unified_tasks.list_tasks()] == [payload["task_id"]]


def _project_task(sid: str, project: Path) -> dict[str, object]:
    return {
        "task_id": "project-test",
        "name": "整理资料",
        "objective": "生成一份可核对的报告",
        "conditions": [{"kind": "file_contains", "path": "result.md", "value": " 完成 "}],
        "deliverables": ["result.md"],
        "session_id": sid,
        "workspace_root": str(project),
    }


@pytest.mark.parametrize("conflict", ["duplicate", "wrong_pointer", "wrong_target"])
async def test_task_detail_links_only_verified_journal_origins_even_after_restart(
    tmp_path: Path,
    conflict: str,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    async with _client(tmp_path, workspace=project) as (client, rt):
        sid = (await client.post("/sessions", json={"title": "项目"})).json()["session_id"]
        assert (await client.post("/tasks", json=_project_task(sid, project))).status_code == 200
        other = {"task_id": "someone-else", "session_id": sid, "name": "B", "objective": "B"}
        assert (await client.post("/tasks", json=other)).status_code == 200
        log = await rt.open_session(sid)
        journal = rt.change_journal
        assert journal is not None
        path = "private-target.md"
        change = journal.record_pending(
            path, True, b"before", b"after", None, None, "propose_patch", sid
        )
        log.turn_start(1, task_id="project-test")
        call = log.tool_call(
            "secret-cid",
            "propose_patch",
            {"path": "private-original"},
            turn=1,
            step=1,
            danger="write",
            target_args=["path"],
        )
        result = log.tool_result(
            ToolResultMessage(tool_call_id="secret-cid"),
            value={
                "change_id": change.id,
                "status": "pending",
                "path": path,
                "diff": "private-diff",
            },
            arguments={"path": path},
            execution=ToolExecution.EXECUTED,
        )
        log.turn_end(1, TurnEndReason.COMPLETED)
        log.turn_start(2, task_id="someone-else")
        log.tool_call(
            "secret-cid", "apply_change", {"change_id": change.id}, turn=2, step=1, danger="write"
        )
        # 两条可达的历史：应用失败后丢弃提案，或应用成功后撤销已落盘的变化。
        applied = conflict != "duplicate"
        if applied:
            journal.set_status(change.id, "applied")
        log.tool_result(
            ToolResultMessage(tool_call_id="secret-cid", is_error=not applied),
            value={
                "change_id": change.id,
                "applied": applied,
                "status": "applied" if applied else "pending",
            },
            execution=ToolExecution.EXECUTED,
        )
        log.turn_end(2, TurnEndReason.COMPLETED)
        log.turn_start(3, task_id="project-test")
        ref = log.tool_call(
            "ref", "revert_change", {"change_id": change.id}, turn=3, step=1, danger="write"
        )
        final = "reverted" if applied else "discarded"
        reverted = log.tool_result(
            ToolResultMessage(tool_call_id="ref"),
            value={
                "change_id": change.id,
                "discarded": not applied,
                "reverted": applied,
                "status": final,
            },
            execution=ToolExecution.EXECUTED,
        )
        journal.set_status(change.id, final)
        log.turn_end(3, TurnEndReason.COMPLETED)
        await log.flush(durable=True)
        expected = {
            "task_id": "project-test",
            "session_id": sid,
            "truncated": False,
            "turns": [
                {
                    "turn": 1,
                    "end_reason": "completed",
                    "tools": [
                        {
                            "step": 1,
                            "call_seq": call.seq,
                            "result_seq": result.seq,
                            "tool": "propose_patch",
                            "outcome": "success",
                            "change_id": change.id,
                        }
                    ],
                },
                {
                    "turn": 3,
                    "end_reason": "completed",
                    "tools": [
                        {
                            "step": 1,
                            "call_seq": ref.seq,
                            "result_seq": reverted.seq,
                            "tool": "revert_change",
                            "outcome": "success",
                            "change_id": change.id,
                        }
                    ],
                },
            ],
        }
        url = "/task-views/project-test"
        with patch.object(journal, "get", wraps=journal.get) as lookup:
            assert "execution_trace" not in (await client.get("/task-views")).text
            assert "execution_trace" not in (await client.get(f"/task-views/{sid}")).text
            lookup.assert_not_called()
        foreign = (await client.get("/task-views/someone-else")).json()["execution_trace"]
        [reference] = foreign["turns"][0]["tools"]
        assert reference["tool"] == "apply_change" and reference["change_id"] is None
        assert reference["outcome"] == ("success" if applied else "failed")
        with patch.object(journal, "get", wraps=journal.get) as lookup:
            response = await client.get(url)
            lookup.assert_called_once_with(change.id)
        assert response.json()["execution_trace"] == expected
        assert "private-" not in response.text and "secret-cid" not in response.text
        with patch.object(journal, "get", return_value=change):
            # 仍然是 pending 的台账可证明来源，不能证明丢弃或撤销。
            trace = (await client.get(url)).json()["execution_trace"]
            assert [turn["tools"][0]["change_id"] for turn in trace["turns"]] == [change.id, None]
        for invalid in (
            None,
            replace(change, session_id="another"),
            replace(change, workspace_root=None),
            replace(change, workspace_root=str(tmp_path / "another")),
            replace(change, status="intent"),
            replace(change, path="backup/" + path),
            replace(change, tool="write_file"),
        ):
            with patch.object(journal, "get", return_value=invalid):
                trace = (await client.get(url)).json()["execution_trace"]
                assert [turn["tools"][0]["change_id"] for turn in trace["turns"]] == [None, None]
        with patch.object(journal, "get", side_effect=OSError("private-storage")):
            failed = await client.get(url)
            assert (
                failed.status_code == 200
                and change.id not in failed.text
                and "private-" not in failed.text
            )

    async with _client(tmp_path, workspace=project) as (client, rt):
        assert (await client.get(url)).json()["execution_trace"] == expected
        log = await rt.open_session(sid)
        log.turn_start(4, task_id="someone-else")
        wrong = log.tool_call(
            "wrong",
            "apply_change",
            {"change_id": "chg_000000000000"},
            turn=4,
            step=1,
            danger="write",
        )
        if conflict == "wrong_target":
            log.tool_result(
                ToolResultMessage(tool_call_id="wrong"),
                value={"change_id": change.id, "applied": True, "status": "applied"},
                execution=ToolExecution.EXECUTED,
            )
        else:
            duplicate = log.tool_call(
                "duplicate",
                "propose_patch",
                {"path": path},
                turn=4,
                step=1,
                danger="write",
                target_args=["path"],
            )
            log.append(
                SessionEventType.TOOL_RESULT,
                {
                    "message": ToolResultMessage(tool_call_id="duplicate").model_dump(mode="json"),
                    "value": {"change_id": change.id, "status": "pending"},
                    "execution": "executed",
                    "turn": 4,
                    "step": 1,
                    "call_seq": wrong.seq if conflict == "wrong_pointer" else duplicate.seq,
                },
            )
        await log.flush(durable=True)
        response = await client.get(url)
        assert change.id not in response.text
        disputed = response.json()["execution_trace"]
        assert [row["tools"][0]["outcome"] for row in disputed["turns"]] == ["success", "success"]
        assert [row["tools"][0]["change_id"] for row in disputed["turns"]] == [None, None]
        assert not (project / path).exists()


async def test_trace_is_bounded_and_distinguishes_execution_from_outcome(tmp_path: Path) -> None:
    async with _client(tmp_path) as (client, rt):
        sid = (await client.post("/sessions", json={"title": "bounded"})).json()["session_id"]
        assert (await client.post("/tasks", json=_project_task(sid, tmp_path))).status_code == 200
        log = await rt.open_session(sid)
        for turn in range(1, 11):
            log.turn_start(turn, task_id="project-test")
            log.turn_end(turn, TurnEndReason.COMPLETED)
        log.turn_start(11, task_id="project-test")
        for n in range(11):
            log.tool_call(str(n), "private-tool", {"arg": "private-arg"}, turn=11, step=1)
            if n < 10:
                phase = {
                    6: ToolExecution.PARTIAL,
                    7: ToolExecution.UNKNOWN,
                    8: ToolExecution.NOT_EXECUTED,
                }.get(n, ToolExecution.EXECUTED)
                log.tool_result(
                    ToolResultMessage(tool_call_id=str(n), is_error=n == 9),
                    code="private-code" if n == 9 else None,
                    execution=phase,
                    action={"detail": "private-action"},
                    value={"change_id": "chg_0123456789ab"},
                )
        log.turn_end(11, TurnEndReason.ERROR, error={"message": "private-error"})
        await log.flush(durable=True)
        response = await client.get("/task-views/project-test")
        assert "private-" not in response.text and "chg_0123456789ab" not in response.text
        trace = response.json()["execution_trace"]
        assert trace["truncated"] and [row["turn"] for row in trace["turns"]] == list(range(2, 12))
        last = trace["turns"][-1]
        assert last["end_reason"] == "error"
        assert [t["tool"] for t in last["tools"]] == ["other"] * 10
        assert [t["outcome"] for t in last["tools"]] == ["success"] * 5 + [
            "partial",
            "unknown",
            "not_executed",
            "failed",
            "unmatched",
        ]
        assert last["tools"][-1]["result_seq"] is None


async def test_project_task_single_save_reconcile_and_restart(tmp_path: Path) -> None:
    async with _client(tmp_path) as (client, rt):
        policy = (await client.get("/settings/effective")).json()
        assert policy["project_task_binding"] is True
        assert policy["project_round_budget"] is True
        assert policy["background_max_steps"] == rt.settings.max_steps
        assert policy["background_execution_policy"] == "disabled"
        sid = (await client.post("/sessions", json={"title": "项目"})).json()["session_id"]
        payload = _project_task(sid, tmp_path)
        svc = rt.unified_tasks
        with patch.object(svc, "_save", wraps=svc._save) as save:
            results = await asyncio.gather(*(client.post("/tasks", json=payload) for _ in range(2)))
            assert sorted(result.status_code for result in results) == [200, 409]
            assert save.call_count == 1
        assert (await client.post("/tasks", json=payload)).json()["detail"]["code"] == "TASK_EXISTS"
        other = await client.post("/tasks", json={**payload, "task_id": "other"})
        assert other.status_code == 409 and other.json()["detail"]["code"] == "TASK_CONFLICT"
        assert svc.get("other") is None
        item = (await client.get("/task-views/project-test")).json()
        assert item["primary_session_id"] == sid and item["cwd"] == str(tmp_path)
        assert item["brief"]["acceptance"][0]["value"] == " 完成 "
        assert not item["running"] and not item["rounds_started"]
        assert svc.get("project-test").task_baseline == {"result.md": None}
        assert (await client.post("/tasks/project-test/control/pause", json={})).status_code == 200
        change = await client.post(f"/sessions/{sid}/workspace", json={"detach": True})
        assert change.status_code == 409 and change.json()["detail"]["code"] == "WORKSPACE_BUSY"
        assert (await rt.open_session(sid)).meta.cwd == str(tmp_path)
    async with _client(tmp_path) as (client, rt):
        (task,) = rt.unified_tasks.list_tasks()
        assert task.id == "project-test" and task.status.value == "paused"
        assert task.links.workspace == str(tmp_path) and task.links.primary_session_id == sid
        assert [event.action for event in task.history] == ["create", "pause"]
        assert (await client.post("/tasks", json=payload)).status_code == 409


async def test_project_task_rejects_drift_busy_and_unsafe_conditions(tmp_path: Path) -> None:
    async with _client(tmp_path) as (client, rt):
        sid = (await client.post("/sessions", json={"title": "项目"})).json()["session_id"]
        payload = _project_task(sid, tmp_path)
        async with rt.session_locks.setdefault(sid, asyncio.Lock()):
            result = await client.post("/tasks", json=payload)
            assert result.status_code == 409 and result.json()["detail"]["code"] == "SESSION_BUSY"
        for change, status in [
            ({"workspace_root": str(tmp_path / "second")}, 409),
            ({"session_id": None}, 400),
            ({"session_id": "  "}, 400),
            ({"objective": "  "}, 400),
            ({"authorization_ref": "untrusted"}, 400),
            ({"description": "a" * 2001}, 422),
            ({"conditions": []}, 400),
            ({"conditions": [{"kind": "file_exists", "path": "x"}] * 21}, 422),
            ({"conditions": [{"kind": "command_exit_zero", "path": ".", "command": "true"}]}, 400),
            ({"deliverables": ["../result.md"]}, 400),
            ({"deliverables": ["C:/result.md"]}, 400),
            ({"deliverables": [".ua/test.md"]}, 403),
        ]:
            rejected = await client.post("/tasks", json={**payload, **change})
            assert rejected.status_code == status
            if status == 403:
                assert rejected.json()["detail"]["code"] == "TASK_PATH_FORBIDDEN"
                assert rt.unified_tasks.get("project-test") is None
        with patch.object(rt, "workspace_accessible", return_value=False):
            rejected = await client.post("/tasks", json=payload)
            assert (
                rejected.status_code == 403
                and rejected.json()["detail"]["code"] == "TASK_ROOT_FORBIDDEN"
            )
            assert rt.unified_tasks.get("project-test") is None
        assert rt.unified_tasks.list_tasks() == []
        assert (await client.post("/tasks", json=payload)).status_code == 200


async def test_task_save_failure_never_becomes_dispatchable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _client(tmp_path) as (client, rt):
        sid = (await client.post("/sessions", json={"title": "项目"})).json()["session_id"]
        payload = _project_task(sid, tmp_path)
        svc = rt.unified_tasks
        parent = svc.create("parent", "上级", "约束")
        initial = parent.model_dump()
        with monkeypatch.context() as mp:

            def fail_save() -> None:
                raise OSError("simulated save error")

            mp.setattr(svc, "_save", fail_save)
            rejected = await client.post("/tasks", json=payload)
            assert rejected.status_code == 503
            assert rejected.json()["detail"]["code"] == "TASK_STORE_UNAVAILABLE"
            with pytest.raises(OSError):
                svc.create("child", "子项", "约束", parent_id="parent")
            assert parent.model_dump() == initial and svc.get("child") is None
        assert svc.current_for_session(sid) is None
        svc.create("unrelated", "另一项", "验证后续写不会带入失败的任务")
    async with _client(tmp_path) as (client, rt):
        assert rt.unified_tasks.current_for_session(sid) is None
        assert rt.unified_tasks.get("child") is None
        assert (await client.post("/tasks", json=payload)).status_code == 200


@pytest.mark.parametrize("detach", [True, False])
async def test_project_rebind_rechecks_occupation_after_meta_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, detach: bool
) -> None:
    second = tmp_path / "second"
    second.mkdir()
    async with _client(tmp_path) as (client, rt):
        rt.add_workspace(second)
        sid = (await client.post("/sessions", json={"title": "换根"})).json()["session_id"]
        other = (await client.post("/sessions", json={"title": "在途"})).json()["session_id"]
        written = asyncio.Event()
        release = asyncio.Event()
        persist = rt.store.update_meta

        async def slow_write(meta: object) -> None:
            await persist(meta)
            if not written.is_set():
                written.set()
                await release.wait()

        monkeypatch.setattr(rt.store, "update_meta", slow_write)
        pending = asyncio.create_task(
            client.post(
                f"/sessions/{sid}/workspace",
                json={"detach": True} if detach else {"path": str(second)},
            )
        )
        try:
            await asyncio.wait_for(written.wait(), 5)
            async with rt.session_locks.setdefault(other, asyncio.Lock()):
                release.set()
                result = await pending
                assert (
                    result.status_code == 409
                    and result.json()["detail"]["code"] == "WORKSPACE_BUSY"
                )
                assert rt.execution.workspace.root == tmp_path
                assert (await rt.open_session(sid)).meta.cwd == str(tmp_path)
        finally:
            release.set()
            await pending


async def test_all_active_task_roots_protect_session_and_worktree(tmp_path: Path) -> None:
    async with _client(tmp_path) as (client, rt):
        sid = (await client.post("/sessions", json={"title": "项目"})).json()["session_id"]
        assert (await client.post("/tasks", json=_project_task(sid, tmp_path))).status_code == 200
        svc = rt.unified_tasks
        svc.create("unbound", "空根", "影子", session_id=sid)
        svc.set_notify_state("unbound", "sent")
        assert svc.current_for_session(sid).id == "unbound"
        assert rt.workspace_route_blocker(sid)
        blocked = await client.post(f"/sessions/{sid}/workspace", json={"detach": True})
        assert blocked.status_code == 409
        assert (await rt.open_session(sid)).meta.cwd == str(tmp_path)


@pytest.mark.parametrize("changed_before_write", [False, True])
async def test_project_mount_compares_resolved_target_before_and_after_meta_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_before_write: bool
) -> None:
    source, other = tmp_path / "project", tmp_path / "other"
    source.mkdir()
    other.mkdir()
    async with _client(tmp_path) as (client, rt):
        rt.add_workspace(source)
        rt.add_workspace(other)
        sid = (await client.post("/sessions", json={"title": "目录漂移"})).json()["session_id"]
        route = f"/sessions/{sid}/workspace"
        assert (await client.post(route, json={"path": str(source)})).status_code == 200
        assert (await client.post("/tasks", json=_project_task(sid, source))).status_code == 200
        resolve = Path.resolve
        persist = rt.store.update_meta
        redirected = changed_before_write
        writes = 0

        def redirect(path: Path, strict: bool = False) -> Path:
            if redirected and path == source:
                return other
            return resolve(path, strict=strict)

        async def change_target(meta: object) -> None:
            nonlocal redirected, writes
            await persist(meta)
            writes += 1
            redirected = True

        with monkeypatch.context() as mp:
            mp.setattr(Path, "resolve", redirect)
            mp.setattr(rt.store, "update_meta", change_target)
            with patch.object(rt, "switch_workspace", wraps=rt.switch_workspace) as switch:
                result = await client.post(route, json={"path": str(source)})
                assert result.status_code == 409
                switch.assert_not_called()
        assert writes == (0 if changed_before_write else 2)
        assert rt.execution.workspace.root == source
        assert (await rt.open_session(sid)).meta.cwd == str(source)


async def test_meta_update_rechecks_object_after_awaiting_session(tmp_path: Path) -> None:
    async with _client(tmp_path) as (client, rt):
        sid = (await client.post("/sessions", json={"title": "保留标题"})).json()["session_id"]
        opened = asyncio.Event()
        release = asyncio.Event()
        load = rt.open_session

        async def delayed(session_id: str):
            log = await load(session_id)
            opened.set()
            await release.wait()
            return log

        with patch.object(rt, "open_session", delayed):
            pending = asyncio.create_task(
                client.patch(f"/sessions/{sid}", json={"title": "过期更新"})
            )
            try:
                await asyncio.wait_for(opened.wait(), 5)
                with patch.object(rt.authorization, "owns_session", return_value=False):
                    release.set()
                    assert (await pending).status_code == 404
            finally:
                release.set()
        assert (await rt.open_session(sid)).meta.title == "保留标题"


async def test_cancelled_mount_holds_lock_until_meta_and_root_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    async with _client(tmp_path) as (client, rt):
        rt.add_workspace(target)
        sid = (await client.post("/sessions", json={"title": "挂载"})).json()["session_id"]
        entered, release = asyncio.Event(), asyncio.Event()
        persist = rt.store.update_meta

        async def slow_write(meta: object) -> None:
            if not entered.is_set():
                entered.set()
                await release.wait()
            await persist(meta)

        monkeypatch.setattr(rt.store, "update_meta", slow_write)
        pending = asyncio.create_task(
            client.post(f"/sessions/{sid}/workspace", json={"path": str(target)})
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            pending.cancel()
            await asyncio.sleep(0)
            assert rt.session_locks[sid].locked() and not pending.done()
            rename = asyncio.create_task(client.patch(f"/sessions/{sid}", json={"title": "已改名"}))
            model = asyncio.create_task(
                client.patch(f"/sessions/{sid}/model", json={"model_id": None})
            )
            await asyncio.sleep(0)
            assert not rename.done() and not model.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert (await rename).status_code == (await model).status_code == 200
        saved = (await rt.open_session(sid)).meta
        assert saved.title == "已改名" and saved.cwd == str(target)
        assert rt.execution.workspace.root == target


@pytest.mark.parametrize("change", ["none", "root", "stopped", "replaced", "claim_lost"])
async def test_approval_resume_rechecks_binding_before_send(tmp_path: Path, change: str) -> None:
    async with _client(tmp_path) as (client, rt):
        sid = (await client.post("/sessions", json={"title": "审批续跑"})).json()["session_id"]
        svc = rt.unified_tasks
        root = tmp_path / "other" if change == "root" else tmp_path
        original = svc.create("original", "原任务", "项目", session_id=sid, workspace=str(root))
        record = await rt.authorization.request_approval(
            ApprovalRequest(
                session_id=sid,
                tool_call_id="call",
                tool="write_file",
                danger=DangerLevel.WRITE,
                reason="test",
            ),
            task_id=original.id,
            expires_at=START + timedelta(hours=1),
        )
        assert await rt.authorization.resolve_approval(record.id, approved=True, actor="user")
        (intent,) = rt.authorization.pending_resumes(session_id=sid)
        with (
            patch.object(Agent, "send") as send,
            patch.object(Agent, "run_turn", return_value=None) as turn,
        ):
            async with rt.session_locks.setdefault(sid, asyncio.Lock()):
                resume = rt.approvals._on_resume_needed(record)
                await asyncio.sleep(0)
                assert not resume.done()
                if change == "claim_lost":
                    svc.attach_proactive_claim(original.id, "missing-claim-proof")
                if change in {"stopped", "replaced"}:
                    svc.create(
                        "second", "后建", "不能接收旧批准", session_id=sid, workspace=str(tmp_path)
                    )
                    if change == "stopped":
                        svc.cancel("second")
            await asyncio.wait_for(resume, 5)
            current = rt.authorization.get_resume(intent.id)
            assert current is not None
            if change == "none":
                send.assert_called_once()
                assert send.call_args.kwargs["task_id"] == original.id
                turn.assert_awaited_once()
                assert current.status is ResumeStatus.PENDING  # 无实际结果就不报已执行。
                assert original.round_budget.used == 1 and not original.dispatch_pending
                assert svc.dispatch_watermark(original.id, "dispatch_approval") is not None
            elif change == "claim_lost":
                assert original.round_budget.used == 0 and not original.dispatch_pending
                assert original.status.value == "paused" and original.run_state == "blocked"
                send.assert_not_called()
                turn.assert_not_awaited()
                assert current.status is ResumeStatus.BLOCKED
                assert (
                    current.reason
                    == "task dispatch unconfirmed; verify budget and execution record"
                )
                assert svc.dispatch_watermark(original.id, "dispatch_approval") is None
            else:
                assert original.round_budget.used == 0
                send.assert_not_called()
                turn.assert_not_awaited()
                assert (
                    current.status is ResumeStatus.BLOCKED
                    and current.reason == "task or approval binding changed"
                )


async def test_round_budget_api_strict_inputs_cas_rollback_and_restart(tmp_path: Path) -> None:
    url = "/tasks/project-test/round-budget"
    async with _client(tmp_path) as (client, rt):
        svc = rt.unified_tasks
        sid = (await client.post("/sessions", json={"title": "轮数"})).json()["session_id"]
        original = _project_task(sid, tmp_path)
        for bad in [0, -1, 1.5, 10001, "2", True, None]:
            assert (
                await client.post("/tasks", json={**original, "round_limit": bad})
            ).status_code == 422
        created = (await client.post("/tasks", json={**original, "round_limit": 1})).json()["task"]
        assert created["round_budget"] == {"limit": 1, "used": 0}
        task = svc.get(created["id"])
        assert (
            await client.post(
                url, json={"expected_revision": task.revision, "additional_rounds": 1}
            )
        ).status_code == 409
        assert svc.record_dispatch(
            task.id, "dispatch_steps", session_id=sid, expected_revision=task.revision, event_seq=0
        )
        svc.finish_dispatch(task, uncertain=False)
        view = (await client.get("/task-views/project-test")).json()
        assert view["status"] == "paused" and view["round_budget"] == {"limit": 1, "used": 1}
        assert view["actions"]["extend_rounds"] and not view["actions"]["resume"]
        assert (await client.post("/tasks/project-test/control/resume", json={})).status_code == 409
        before = task.model_dump()
        payload = {"expected_revision": view["revision"], "additional_rounds": 3}
        for patch_fields in (
            {"additional_rounds": 0},
            {"additional_rounds": True},
            {"expected_revision": "4"},
            {"used": 0},
        ):
            assert (await client.post(url, json={**payload, **patch_fields})).status_code == 422
        with pytest.raises(TaskManagementError, match="only the user"):
            svc.extend_round_budget(
                task.id, actor=TaskActor.MODEL, additional=1, expected_revision=task.revision
            )
        async with rt.session_locks.setdefault(sid, asyncio.Lock()):
            busy = await client.post(url, json=payload)
            assert busy.status_code == 409 and busy.json()["detail"]["code"] == "SESSION_BUSY"
        with patch.object(svc, "_save", side_effect=OSError("readonly")):
            assert (await client.post(url, json=payload)).status_code == 503
        assert task.model_dump() == before
        svc.create("next", "无关", "不能覆盖")
    async with _client(tmp_path) as (client, rt):
        task = rt.unified_tasks.get("project-test")
        assert task.model_dump() == before
        both = await asyncio.gather(client.post(url, json=payload), client.post(url, json=payload))
        assert sorted(r.status_code for r in both) == [200, 409]
        assert (
            next(r for r in both if r.status_code == 409).json()["detail"]["code"] == "TASK_STALE"
        )
        updated = next(r for r in both if r.status_code == 200).json()["task"]
        assert (
            updated["status"] == "paused"
            and updated["revision"] == payload["expected_revision"] + 1
        )
        assert updated["round_budget"] == {"limit": 4, "used": 1}
    async with _client(tmp_path) as (client, rt):
        assert (await client.post(url, json=payload)).status_code == 409
        view = (await client.get("/task-views/project-test")).json()
        assert view["round_budget"] == {"limit": 4, "used": 1} and view["actions"]["resume"]
        result = await client.post("/tasks/project-test/control/resume", json={})
        assert (
            result.status_code == 200
            and result.json()["task"]["round_budget"] == view["round_budget"]
        )
        assert (
            sum(row.action == "extend_rounds" for row in rt.unified_tasks.history("project-test"))
            == 1
        )


@pytest.mark.parametrize("host", ["api", "runtime"])
async def test_cross_session_message_uses_formal_budget_on_both_hosts(
    tmp_path: Path, host: str
) -> None:
    fake = FakeLlm([text_stream("协作答复"), text_stream("独立对话")])
    async with _client(tmp_path, fake=fake) as (client, rt):
        source = (await client.post("/sessions", json={"title": "来源"})).json()["session_id"]
        target = (await client.post("/sessions", json={"title": "目标"})).json()["session_id"]
        free = (await client.post("/sessions", json={"title": "独立"})).json()["session_id"]
        if host == "runtime":
            rt.session_sender = None
        svc = rt.unified_tasks
        task = svc.create(
            "cross",
            "协作",
            "按预算答复",
            session_id=target,
            workspace=str(tmp_path),
            round_limit=1,
        )
        original_send = Agent.send
        with patch.object(Agent, "send", autospec=True, side_effect=original_send) as send:
            first = await rt.send_session_message(target, "继续原任务", from_session=source)
            assert first["ok"] and first["reason"] == "completed" and first["text"] == "协作答复"
            send.assert_called_once()
            assert send.call_args.kwargs == {"source": "driver", "task_id": task.id}
            assert task.round_budget.used == 1 and task.status.value == "paused"
            assert not task.dispatch_pending and fake.calls == 1
            assert svc.dispatch_watermark(task.id, "dispatch_session_message") is not None
            second = await rt.send_session_message(target, "不能超额", from_session=source)
            assert second == {"ok": False, "error": "task_dispatch_refused"}
            assert send.call_count == 1 and fake.calls == 1 and task.round_budget.used == 1
        ordinary = await rt.send_session_message(free, "独立会话", from_session=source)
        assert ordinary["ok"] and ordinary["text"] == "独立对话" and fake.calls == 2
        assert task.round_budget.used == 1 and svc.dispatch_for_session(free) is None
        restored = type(svc)(svc.path).get(task.id)
        assert restored.round_budget.used == 1 and restored.status.value == "paused"


async def test_detached_claim_approval_refuses_new_credentials_in_runtime_broker(
    tmp_path: Path,
) -> None:
    async with _client(tmp_path) as (client, rt):
        sid = (await client.post("/sessions", json={"title": "认领失效"})).json()["session_id"]
        svc, auth, broker = rt.unified_tasks, rt.authorization, rt.approvals
        task = svc.create("claim", "审批", "保持原任务", session_id=sid, workspace=str(tmp_path))
        svc.attach_proactive_claim(task.id, "missing-proof")
        waiting = asyncio.create_task(
            broker.approve(
                ApprovalRequest(
                    session_id=sid,
                    task_id=task.id,
                    tool_call_id="claim-call",
                    tool="write_file",
                    danger=DangerLevel.WRITE,
                    reason="claim test",
                )
            )
        )
        try:
            [record] = await broker.wait_for_pending()
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            before = task.model_dump()
            assert not await broker.resolve(record.id, approved=True, actor="user")
            assert broker.pending(sid) == [record]
            assert not auth.list_tokens() and not auth.pending_resumes(session_id=sid)
            assert task.model_dump() == before and task.round_budget.used == 0
            assert await broker.resolve(record.id, approved=False, actor="user")
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
