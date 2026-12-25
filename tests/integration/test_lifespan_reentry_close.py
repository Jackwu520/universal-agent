"""回归：同一 Runtime 重复进入/退出 API lifespan 时 lifecycle 与钩子必须完全收干净。

`Runtime.close()` 的资源拆卸是一次性闭锁；`reset_lifecycle()` 会在重新进入 lifespan 时
换上新的登记表。每轮退出都必须停止当前 lifecycle，否则新登记的 task-driver / 提醒循环
会残留在 RUNNING 状态，且审批/通知钩子会在多轮之间叠加。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm
from universal_agent.agent.runtime_events import EVENT_NOTICE
from universal_agent.bootstrap.application import Runtime
from universal_agent.bootstrap.lifecycle import LifecycleState
from universal_agent.bootstrap.persistent import PersistentTaskDriver
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.security.permission import PermissionMode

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
        task_driver=True,
        task_driver_poll_s=0.02,
        task_driver_max_concurrent=1,
    )


async def _runtime(tmp_path: Path) -> Runtime:
    registry = LlmRegistry()
    registry.register(FakeLlm([]), name="fake", make_default=SELECTION)
    return await Runtime.create(_settings(tmp_path), llm=registry)


def _registered_driver(runtime: Runtime) -> PersistentTaskDriver:
    matched = [svc for svc in runtime.lifecycle._services if svc.name == "task-driver"]
    assert len(matched) == 1, "每个生命周期只应登记一个 task-driver"
    start = matched[0].start
    assert isinstance(getattr(start, "__self__", None), PersistentTaskDriver)
    return start.__self__


def test_three_lifespan_cycles_stop_lifecycle_and_do_not_stack_hooks(tmp_path: Path) -> None:
    """三轮 lifespan 进出后每轮都干净停止，通知/审批钩子不叠加，重复 close 幂等。"""
    runtime = asyncio.run(_runtime(tmp_path))
    app = create_app(_settings(tmp_path), runtime=runtime)
    original_approval_event = runtime.approvals._on_approval_event
    original_listeners = runtime.notice_bus.listener_count(EVENT_NOTICE)

    drivers: list[PersistentTaskDriver] = []
    for _ in range(3):
        with TestClient(app) as client:
            assert client.get("/healthz").json() == {"status": "ok"}
            assert runtime.lifecycle.state is LifecycleState.RUNNING
            driver = _registered_driver(runtime)
            assert driver not in drivers, "每轮 lifespan 应构造新的驱动实例"
            drivers.append(driver)
            assert driver._loop_task is not None and not driver._loop_task.done()
            assert runtime.lifecycle.service_names.count("task-driver") == 1
            assert runtime.notifications is not None
            assert callable(runtime.notifications._notify_state_sink)
        assert runtime.lifecycle.state is LifecycleState.STOPPED
        assert driver._loop_task is None, "退出 lifespan 后驱动循环必须已停止"

    assert runtime.approvals._on_approval_event is original_approval_event
    assert runtime.notice_bus.listener_count(EVENT_NOTICE) == original_listeners
    assert runtime.notifications is not None
    assert callable(runtime.notifications._notify_state_sink)

    async def _close_twice() -> None:
        await runtime.close()
        await runtime.close()

    asyncio.run(_close_twice())
    assert runtime.lifecycle.state is LifecycleState.STOPPED
