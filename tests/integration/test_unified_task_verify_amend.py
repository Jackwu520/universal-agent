"""B3（12-01 + 12-02）：统一任务权威重新核验与完整 requirements 改要求。

修前红：`/tasks/{id}/reverify` 尚不存在（404），前端把“重新核验”写成人工
`verified=true`；改要求只提交 `[reason]` 覆盖原 requirements。
修后绿：新端点复用 `evaluate_task_verification`（SYSTEM 来源），无有效验收
依据/命令型条件不受信时不得虚假通过；重复点击幂等；改要求保留完整列表。
"""

from __future__ import annotations

import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.security.permission import PermissionMode
from universal_agent.session.store import SessionMeta

START = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
SELECTION = ModelSelection(provider="fake", model="m")
LOCAL_CONTROL = {"x-ua-control-token": "temporary-task-fixture-only"}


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
        scheduler_poll_s=3600.0,
        event_poll_s=3600.0,
    )


class _ManualClock:
    def __init__(self) -> None:
        self._now = START
        self._monotonic = 1000.0

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic


@asynccontextmanager
async def _client(tmp_path: Path):
    config = _settings(tmp_path)
    registry = LlmRegistry()
    registry.register(FakeLlm([]), name="fake", make_default=SELECTION)
    rt = await Runtime.create(config, llm=registry, clock=_ManualClock())
    app = create_app(config, runtime=rt, control_token=LOCAL_CONTROL["x-ua-control-token"])
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=10
        ) as client:
            assert (await client.get("/tasks")).status_code == 403
            assert (
                await client.get("/api/admin/session", headers=LOCAL_CONTROL)
            ).status_code == 200
            yield client, rt


async def _create_task(
    client: httpx.AsyncClient,
    task_id: str,
    *,
    requirements: list[str] | None = None,
    conditions: list[dict[str, Any]] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "task_id": task_id,
        "name": f"任务 {task_id}",
        "objective": "交付报告",
    }
    if requirements is not None:
        payload["requirements"] = requirements
    if conditions is not None:
        payload["conditions"] = conditions
    response = await client.post("/tasks", json=payload)
    assert response.status_code == 200, response.text


async def test_reverify_runs_authoritative_evaluator_and_does_not_fake_pass(
    tmp_path: Path,
) -> None:
    """验收文件缺失 → 系统重新核验不通过（verified=False, source=system），不标已完成。"""
    async with _client(tmp_path) as (client, _rt):
        await _create_task(
            client,
            "verify-fail",
            conditions=[{"kind": "file_exists", "path": "missing-report.md"}],
        )
        response = await client.post("/tasks/verify-fail/reverify", json={})
        assert response.status_code == 200, response.text
        task = response.json()["task"]
        assert task["verification"]["verified"] is False
        assert task["verification"]["source"] == "system"
        assert task["status"] != "completed"
        assert "验收条件未满足" in task["verification"]["reason"]


async def test_reverify_passing_acceptance_marks_verified_by_system(tmp_path: Path) -> None:
    """验收文件真实存在且满足条件 → SYSTEM 权威核验通过并完成，与人工核验来源区分。"""
    async with _client(tmp_path) as (client, _rt):
        await _create_task(
            client,
            "verify-pass",
            conditions=[{"kind": "file_exists", "path": "report.md"}],
        )
        (tmp_path / "report.md").write_text("delivered", encoding="utf-8")
        response = await client.post("/tasks/verify-pass/reverify", json={})
        assert response.status_code == 200, response.text
        task = response.json()["task"]
        assert task["verification"]["verified"] is True
        assert task["verification"]["source"] == "system"
        assert task["status"] == "completed"

        # 人工核验入口仍保留 USER 来源，不能被系统重新核验冒充。
        await _create_task(client, "manual-pass")
        manual = await client.post(
            "/tasks/manual-pass/verify", json={"verified": True, "reason": "人工确认"}
        )
        assert manual.status_code == 200
        assert manual.json()["task"]["verification"]["source"] == "user"


async def test_reverify_uses_task_workspace_not_runtime_default(tmp_path: Path) -> None:
    """使用任务绑定的工作区与基线，而不是运行期默认工作区。"""
    runtime_ws = tmp_path / "runtime_ws"
    task_ws = tmp_path / "task_ws"
    runtime_ws.mkdir()
    task_ws.mkdir()
    async with _client(runtime_ws) as (client, rt):
        await _create_task(
            client,
            "ws-task",
            conditions=[{"kind": "file_exists", "path": "report.md"}],
        )
        rt.unified_tasks.bind_task_workspace("ws-task", task_ws)
        denied = await client.post("/tasks/ws-task/reverify", json={})
        assert denied.status_code == 409
        assert denied.json()["detail"]["code"] == "TASK_WORKSPACE_UNRESOLVED"
        rt.add_workspace(task_ws)
        # 默认工作区有文件、任务工作区没有 → 不得误判通过。
        assert rt.settings.workspace == runtime_ws != task_ws
        (runtime_ws / "report.md").write_text("wrong workspace", encoding="utf-8")
        failed = await client.post("/tasks/ws-task/reverify", json={})
        assert failed.status_code == 200
        assert failed.json()["task"]["verification"]["verified"] is False
        assert failed.json()["task"]["status"] != "completed"

        # 任务工作区真实交付 → 通过。
        (task_ws / "report.md").write_text("right workspace", encoding="utf-8")
        passed = await client.post("/tasks/ws-task/reverify", json={})
        assert passed.status_code == 200
        assert passed.json()["task"]["verification"]["verified"] is True
        assert passed.json()["task"]["status"] == "completed"


async def test_reverify_without_acceptance_basis_does_not_pass(tmp_path: Path) -> None:
    """没有权威验收条件时不得虚假通过。"""
    async with _client(tmp_path) as (client, _rt):
        await _create_task(client, "no-basis")
        response = await client.post("/tasks/no-basis/reverify", json={})
        assert response.status_code == 200
        task = response.json()["task"]
        assert task["verification"]["verified"] is False
        assert task["verification"]["source"] == "system"
        assert "等待人工确认" in task["verification"]["reason"]
        assert task["status"] != "completed"


async def test_reverify_does_not_execute_command_acceptance(tmp_path: Path) -> None:
    """命令型验收条件保持 allow_commands=False 限制：不执行命令、不虚假通过。"""
    command = f"\"{sys.executable}\" -c \"open('marker.txt','w').write('x')\""
    async with _client(tmp_path) as (client, _rt):
        await _create_task(
            client,
            "cmd-task",
            conditions=[{"kind": "command_exit_zero", "path": ".", "command": command}],
        )
        response = await client.post("/tasks/cmd-task/reverify", json={})
        assert response.status_code == 200
        task = response.json()["task"]
        assert task["verification"]["verified"] is False
        assert task["status"] != "completed"
        assert not (tmp_path / "marker.txt").exists(), "重新核验不得执行模型/API 侧命令条件"


async def test_reverify_after_requirements_change_does_not_reuse_old_pass(
    tmp_path: Path,
) -> None:
    """要求变更清空旧核验结论；后续重新核验按当前工作区重算，不复用旧通过结论。"""
    async with _client(tmp_path) as (client, _rt):
        await _create_task(
            client,
            "amend-reverify",
            requirements=["要求 A"],
            conditions=[{"kind": "file_exists", "path": "report.md"}],
        )
        report = tmp_path / "report.md"
        report.write_text("v1", encoding="utf-8")
        first = await client.post("/tasks/amend-reverify/reverify", json={})
        assert first.json()["task"]["verification"]["verified"] is True
        assert first.json()["task"]["status"] == "completed"

        amended = await client.patch(
            "/tasks/amend-reverify/brief",
            json={
                "requirements": ["要求 A", "要求 B"],
                "reason": "追加要求",
            },
        )
        assert amended.status_code == 200
        amended_task = amended.json()["task"]
        assert amended_task["brief"]["requirements"] == ["要求 A", "要求 B"]
        assert amended_task["requirements_version"] == 2
        assert amended_task["verification"] is None

        report.unlink()
        second = await client.post("/tasks/amend-reverify/reverify", json={})
        assert second.status_code == 200
        task = second.json()["task"]
        assert task["verification"]["verified"] is False
        assert task["verification"]["source"] == "system"


async def test_reverify_repeated_click_has_no_duplicate_terminal_side_effect(
    tmp_path: Path,
) -> None:
    """重复点击重新核验：已核验通过后再次请求不重复触发终态回调/修订号增长。"""
    async with _client(tmp_path) as (client, rt):
        await _create_task(
            client,
            "idempotent",
            conditions=[{"kind": "file_exists", "path": "report.md"}],
        )
        (tmp_path / "report.md").write_text("done", encoding="utf-8")
        terminal: list[tuple[str, str, str | None]] = []

        def _callback(task_id: str, status: str, session_id: str | None) -> None:
            terminal.append((task_id, status, session_id))

        rt.unified_tasks.register_terminal_callback(_callback)
        first = await client.post("/tasks/idempotent/reverify", json={})
        assert first.status_code == 200
        first_task = first.json()["task"]
        assert first_task["status"] == "completed"
        assert first_task["verification"]["verified"] is True
        assert len(terminal) == 1

        second = await client.post("/tasks/idempotent/reverify", json={})
        assert second.status_code == 200
        second_task = second.json()["task"]
        assert second_task["revision"] == first_task["revision"]
        assert len(terminal) == 1, "重复点击不得重复触发终态副作用"


async def test_amend_brief_keeps_full_requirements_contract(tmp_path: Path) -> None:
    """D2=A：后端 PATCH /brief 契约不变——提交完整列表即完整保存（含原条目与新增）。"""
    async with _client(tmp_path) as (client, _rt):
        await _create_task(client, "amend-list", requirements=["原要求 1", "原要求 2"])
        response = await client.patch(
            "/tasks/amend-list/brief",
            json={
                "requirements": ["原要求 1", "原要求 2（已编辑）", "新增要求 3"],
                "reason": "编辑并追加",
            },
        )
        assert response.status_code == 200
        task = response.json()["task"]
        assert task["brief"]["requirements"] == [
            "原要求 1",
            "原要求 2（已编辑）",
            "新增要求 3",
        ]


async def test_reverify_rejects_when_primary_session_cannot_be_opened(tmp_path: Path) -> None:
    """R3-1：主会话打不开导致工作区无法确定时，不得拿默认工作区的文件误判通过。"""
    async with _client(tmp_path) as (client, rt):
        await _create_task(
            client,
            "orphan-session",
            conditions=[{"kind": "file_exists", "path": "report.md"}],
        )
        rt.unified_tasks.bind_session("orphan-session", "missing-session-id")
        # 默认工作区放一份能通过验收的文件：修复前会借此把任务误判为已完成。
        (tmp_path / "report.md").write_text("wrong workspace", encoding="utf-8")
        assert (await client.post("/tasks/orphan-session/reverify", json={})).status_code == 404
        response = await client.post(
            "/tasks/orphan-session/reverify", json={}, headers=LOCAL_CONTROL
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "TASK_WORKSPACE_UNRESOLVED"
        task = rt.unified_tasks.get("orphan-session")
        assert task is not None
        assert task.verification is None or task.verification.verified is False
        assert str(getattr(task.status, "value", task.status)) != "completed"


async def test_reverify_rejects_when_primary_session_has_no_workspace(tmp_path: Path) -> None:
    """R3-1：会话记录里没有工作区时同样算无法确定，不得退回默认工作区。"""
    async with _client(tmp_path) as (client, rt):
        await _create_task(
            client,
            "cwdless-task",
            conditions=[{"kind": "file_exists", "path": "report.md"}],
        )
        await rt.store.create(
            SessionMeta(session_id="cwdless-session", created=START, cwd=None, personal=True)
        )
        rt.unified_tasks.bind_session("cwdless-task", "cwdless-session")
        (tmp_path / "report.md").write_text("wrong workspace", encoding="utf-8")
        assert (await client.post("/tasks/cwdless-task/reverify", json={})).status_code == 404
        response = await client.post("/tasks/cwdless-task/reverify", json={}, headers=LOCAL_CONTROL)
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "TASK_WORKSPACE_UNRESOLVED"
        task = rt.unified_tasks.get("cwdless-task")
        assert task is not None
        assert task.verification is None or task.verification.verified is False
        assert str(getattr(task.status, "value", task.status)) != "completed"


async def test_reverify_uses_primary_session_workspace(tmp_path: Path) -> None:
    """主会话有明确工作区时按该工作区验收（不依赖默认工作区）。"""
    session_ws = tmp_path / "session_ws"
    session_ws.mkdir()
    async with _client(tmp_path) as (client, rt):
        await _create_task(
            client,
            "session-ws-task",
            conditions=[{"kind": "file_exists", "path": "report.md"}],
        )
        rt.add_workspace(session_ws)
        log = await rt.new_session(cwd=session_ws)
        rt.unified_tasks.bind_session("session-ws-task", log.meta.session_id)
        (session_ws / "report.md").write_text("delivered", encoding="utf-8")
        response = await client.post("/tasks/session-ws-task/reverify", json={})
        assert response.status_code == 200, response.text
        task = response.json()["task"]
        assert task["verification"]["verified"] is True
        assert task["status"] == "completed"
