"""TASK-07 对外任务管理接口与 Runtime 接线的进程内端到端测试。

用 httpx.ASGITransport 直接驱动 FastAPI（不启真实端口），FakeLlm 不参与任何
模型调用：这里验证的是用户/设备侧接口与统一任务服务的真实装配，不验证模型行为。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx

from fakes.fake_llm import FakeLlm
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.interfaces.api.app import create_app
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

START = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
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
        task_driver=False,
        scheduler_poll_s=3600.0,
        event_poll_s=3600.0,
    )


@asynccontextmanager
async def _client(tmp_path: Path):
    config = _settings(tmp_path)
    registry = LlmRegistry()
    registry.register(FakeLlm([]), name="fake", make_default=SELECTION)
    clock = _ManualClock()
    rt = await Runtime.create(config, llm=registry, clock=clock)
    app = create_app(config, runtime=rt)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=10
        ) as client:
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
