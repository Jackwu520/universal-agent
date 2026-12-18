"""HTTP 服务宿主的统一生命周期与显式停止控制面。

这里覆盖进程内可确定验证的部分：lifespan 启动/停止登记组件、启动失败清理、
同一个 app 重复进入不叠加循环、`/control/stop` 的回环与令牌校验。真实进程启停见
`test_backend_process.py`。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.interfaces.api.app import create_app
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.bootstrap.lifecycle import LifecycleState
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")


def _settings(tmp_path: Path, *, task_driver: bool) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=task_driver,
        task_driver_poll_s=0.05,
        task_driver_max_concurrent=1,
    )


async def _runtime(settings: Settings) -> Runtime:
    registry = LlmRegistry()
    registry.register(FakeLlm([text_stream("hi")]), name="fake", make_default=SELECTION)
    return await Runtime.create(settings, llm=registry)


def _run(coro):
    return asyncio.run(coro)


def test_lifespan_starts_registered_services_and_stops_them_on_exit(tmp_path: Path) -> None:
    settings = _settings(tmp_path, task_driver=True)
    runtime = _run(_runtime(settings))
    assert runtime.lifecycle.state is LifecycleState.IDLE

    app = create_app(settings, runtime=runtime)
    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert runtime.lifecycle.state is LifecycleState.RUNNING
        assert runtime.lifecycle.service_names == ("reminders", "events", "task-driver")
        assert runtime.reminders is not None and runtime.reminders._running is True
        assert runtime.events is not None and runtime.events.running is True

    assert runtime.lifecycle.state is LifecycleState.STOPPED
    assert runtime.reminders is not None and runtime.reminders._running is False
    assert runtime.reminders._task is None
    assert runtime.events is not None and runtime.events.running is False
    assert runtime.events._task is None


def test_lifespan_without_task_driver_only_registers_reminders(tmp_path: Path) -> None:
    settings = _settings(tmp_path, task_driver=False)
    runtime = _run(_runtime(settings))

    app = create_app(settings, runtime=runtime)
    with TestClient(app):
        assert runtime.lifecycle.state is LifecycleState.RUNNING
        assert runtime.lifecycle.service_names == ("reminders", "events")
    assert runtime.lifecycle.state is LifecycleState.STOPPED


def test_partial_startup_failure_cleans_up_started_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from universal_agent.platform.bootstrap.persistent import PersistentTaskDriver

    settings = _settings(tmp_path, task_driver=True)
    runtime = _run(_runtime(settings))

    def boom(self: PersistentTaskDriver) -> None:
        raise RuntimeError("driver start boom")

    monkeypatch.setattr(PersistentTaskDriver, "start", boom)
    app = create_app(settings, runtime=runtime)
    with pytest.raises(RuntimeError, match="driver start boom"), TestClient(app):
        pass

    # reminders 先启动成功，必须被启动失败路径收干净；不能留下后台循环。
    assert runtime.reminders is not None
    assert runtime.reminders._running is False
    assert runtime.reminders._task is None
    assert runtime.events is not None
    assert runtime.events.running is False
    assert runtime.events._task is None
    assert runtime.lifecycle.state is LifecycleState.STOPPED


def test_reentering_same_app_recreates_lifecycle_without_duplicate_loops(tmp_path: Path) -> None:
    settings = _settings(tmp_path, task_driver=False)
    runtime = _run(_runtime(settings))
    app = create_app(settings, runtime=runtime)

    with TestClient(app) as first:
        assert first.get("/healthz").status_code == 200
        assert runtime.lifecycle.state is LifecycleState.RUNNING
    assert runtime.lifecycle.state is LifecycleState.STOPPED

    with TestClient(app) as second:
        assert second.get("/healthz").status_code == 200
        assert runtime.lifecycle.state is LifecycleState.RUNNING
        assert runtime.lifecycle.service_names == ("reminders", "events")
        assert runtime.reminders is not None and runtime.reminders._running is True
        assert runtime.events is not None and runtime.events.running is True
    assert runtime.lifecycle.state is LifecycleState.STOPPED
    assert runtime.reminders is not None and runtime.reminders._task is None
    assert runtime.events is not None and runtime.events.running is False
    assert runtime.events._task is None


async def test_runtime_close_stops_started_reminders(tmp_path: Path) -> None:
    settings = _settings(tmp_path, task_driver=False)
    runtime = await _runtime(settings)
    assert runtime.reminders is not None

    await runtime.lifecycle.start()
    assert runtime.reminders._task is not None
    assert runtime.events is not None and runtime.events._task is not None
    await runtime.close()

    assert runtime.lifecycle.state is LifecycleState.STOPPED
    assert runtime.reminders._running is False
    assert runtime.reminders._task is None
    assert runtime.events.running is False
    assert runtime.events._task is None


def test_control_stop_requires_loopback_and_valid_token(tmp_path: Path) -> None:
    settings = _settings(tmp_path, task_driver=False)
    runtime = _run(_runtime(settings))
    called: list[str] = []
    app = create_app(
        settings,
        runtime=runtime,
        control_token="secret-token",
        request_stop=lambda: called.append("stop"),
    )

    with TestClient(app, client=("10.0.0.5", 50000)) as remote:
        blocked = remote.post("/control/stop", headers={"X-UA-Control-Token": "secret-token"})
        assert blocked.status_code == 403
        assert blocked.json()["detail"]["code"] == "LOCAL_LOOPBACK_ONLY"

    with TestClient(app, client=("127.0.0.1", 50000)) as local:
        missing = local.post("/control/stop")
        assert missing.status_code == 403
        assert missing.json()["detail"]["code"] == "CONTROL_TOKEN_INVALID"

        wrong = local.post("/control/stop", headers={"X-UA-Control-Token": "wrong"})
        assert wrong.status_code == 403
        assert wrong.json()["detail"]["code"] == "CONTROL_TOKEN_INVALID"

        assert called == []
        ok = local.post("/control/stop", headers={"X-UA-Control-Token": "secret-token"})
        assert ok.status_code == 200
        assert ok.json() == {"status": "stopping"}
        assert called == ["stop"]

    assert runtime.lifecycle.state is LifecycleState.STOPPED


def test_control_stop_endpoint_absent_without_control_token(tmp_path: Path) -> None:
    settings = _settings(tmp_path, task_driver=False)
    runtime = _run(_runtime(settings))
    app = create_app(settings, runtime=runtime)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        response = client.post("/control/stop")
        assert response.status_code == 404


async def test_cli_single_turn_does_not_start_background_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ua run` 保持单次执行语义：不启动绝对路径的常驻组件/提醒调度。"""
    from types import SimpleNamespace

    from universal_agent.interfaces.cli import cli
    from universal_agent.platform.bootstrap.lifecycle import RuntimeLifecycle

    settings = _settings(tmp_path, task_driver=False)
    runtime = await _runtime(settings)
    starts: list[object] = []
    original_start = RuntimeLifecycle.start

    async def spy_start(self: RuntimeLifecycle) -> None:
        starts.append(self)
        await original_start(self)

    monkeypatch.setattr(RuntimeLifecycle, "start", spy_start)
    monkeypatch.setattr(
        cli, "Runtime", SimpleNamespace(create=lambda _settings: _async_value(runtime))
    )

    code = await cli._single_turn(settings, "你好", session_id=None, approver=None)

    assert code == 0
    assert starts == [], "单次执行不得启动后台生命周期"
    assert runtime.lifecycle.state is LifecycleState.STOPPED
    assert runtime.reminders is not None and runtime.reminders._task is None


async def _async_value(value):
    return value
