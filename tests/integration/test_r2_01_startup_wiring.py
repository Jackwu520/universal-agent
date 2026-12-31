"""R2-01 回归：UA-R1 重组后后台任务服务启动、通知回写/恢复与驱动生命周期接线。

本专项修复两处重组遗漏的延迟导入（`PersistentTaskDriver` 初始化时的通知态回写槽、
首次扫描时的任务通知恢复）。这里用真实 Runtime 装配 + 确定性 FakeLlm 验证：

- R201-T02：驱动初始化真的把通知状态回写槽注册到通知服务，且回写生效；
- R201-T03：后台循环首次扫描真的执行任务通知恢复，重复启动不重复产生通知；
- R201-T04：驱动停止后可以在同一 Runtime 上重新启动；
- R201-T06：通知服务不存在时按既有降级行为继续工作；
- R201-T07：默认驱动配置下的重复进入/退出不产生重复驱动或残留循环。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.bootstrap.lifecycle import LifecycleState
from universal_agent.bootstrap.persistent import PersistentTaskDriver, RuntimeTaskHost
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.kernel.task import TaskVerification
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.notification.contracts import (
    NoticeSource,
    NoticeType,
)
from universal_agent.notification.service import (
    NoticeRequest,
    notify_phase_from_notification,
)
from universal_agent.security.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")
TASK_ID = "r201-t03"


def _settings(tmp_path: Path, *, task_driver: bool = False) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=task_driver,
        task_driver_poll_s=0.02,
        task_driver_max_concurrent=1,
    )


async def _runtime(tmp_path: Path, *, task_driver: bool = False) -> Runtime:
    registry = LlmRegistry()
    registry.register(FakeLlm([]), name="fake", make_default=SELECTION)
    return await Runtime.create(_settings(tmp_path, task_driver=task_driver), llm=registry)


async def _wait_until[T](
    predicate: Callable[[], T | None], *, what: str, limit_s: float = 5.0
) -> T:
    deadline = asyncio.get_running_loop().time() + limit_s
    while asyncio.get_running_loop().time() < deadline:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(0.01)
    raise AssertionError(f"timed out waiting for {what}")


def _loop_tasks() -> list[asyncio.Task[object]]:
    return [task for task in asyncio.all_tasks() if task.get_name().startswith("task-driver")]


def _registered_driver(runtime: Runtime) -> PersistentTaskDriver:
    services = runtime.lifecycle._services
    matched = [svc for svc in services if svc.name == "task-driver"]
    assert len(matched) == 1, "每个生命周期只应登记一个 task-driver"
    start = matched[0].start
    assert callable(start) and isinstance(getattr(start, "__self__", None), PersistentTaskDriver)
    return start.__self__


async def test_r201_t02_driver_init_registers_notify_state_sink(tmp_path: Path) -> None:
    """驱动初始化时把通知状态回写槽注册到通知服务，通知产生后能真实回写任务四态。"""
    runtime = await _runtime(tmp_path)
    try:
        notifications = runtime.notifications
        assert notifications is not None
        assert notifications._notify_state_sink is None, "Runtime.create 不应抢先注册回写槽"

        task = runtime.unified_tasks.create(
            "r201-t02",
            "通知回写",
            "把通知状态回写到任务",
            workspace=str(tmp_path),
            session_id="s_r201_t02",
        )
        driver = PersistentTaskDriver(runtime, RuntimeTaskHost(runtime), poll_interval_s=0.05)
        assert driver is not None
        assert callable(notifications._notify_state_sink), "驱动初始化必须注册回写槽"

        note = await notifications.raise_notice(
            NoticeRequest(
                source=NoticeSource.TASK,
                type=NoticeType.TASK_COMPLETED,
                title="任务完成",
                body="ok",
                task_id=task.id,
                session_id="s_r201_t02",
                channels=["inapp"],
            )
        )
        assert note is not None
        stored = runtime.unified_tasks.get(task.id)
        assert stored.notify_state == notify_phase_from_notification(note)
        assert stored.notify_state != "", "回写槽必须真的把通知四态写回任务"
    finally:
        await runtime.close()


async def test_r201_t03_first_scan_recovers_task_notifications_once(tmp_path: Path) -> None:
    """后台循环首次扫描真的执行通知恢复：终态任务补发通知并回写四态，重复启动不重复。"""
    runtime = await _runtime(tmp_path)
    try:
        runtime.unified_tasks.create(
            TASK_ID,
            "通知恢复目标",
            "终态任务通知补偿",
            workspace=str(tmp_path),
            session_id="s_r201_t03",
        )
        runtime.unified_tasks.complete(TASK_ID, TaskVerification(verified=True, reason="done"))
        runtime.unified_tasks.set_notify_state(TASK_ID, "pending", reason="crash window")

        driver = PersistentTaskDriver(runtime, RuntimeTaskHost(runtime), poll_interval_s=0.02)
        driver.start()
        try:
            notices = await _wait_until(
                lambda: runtime.notifications.list_for_task(TASK_ID) or None,
                what="recovery notification emitted by first scan",
            )
            await _wait_until(
                lambda: runtime.unified_tasks.get(TASK_ID).notify_state != "pending" or None,
                what="notify_state reconciled",
            )
        finally:
            await driver.stop()

        assert not _loop_tasks(), "停止后不得残留驱动循环"
        assert [notice.type for notice in notices] == [NoticeType.TASK_COMPLETED]
        assert runtime.unified_tasks.get(TASK_ID).notify_state != "pending"
        first_count = len(notices)

        # 再启动一个新的驱动：恢复逻辑会再次运行，但已有当前版本通知，不应重复补发。
        second = PersistentTaskDriver(runtime, RuntimeTaskHost(runtime), poll_interval_s=0.02)
        second.start()
        try:
            await asyncio.sleep(0.08)
        finally:
            await second.stop()
        assert len(runtime.notifications.list_for_task(TASK_ID)) == first_count
    finally:
        await runtime.close()


async def test_r201_t04_driver_can_restart_after_stop(tmp_path: Path) -> None:
    """同一 Runtime 上驱动停止后可以再次启动，重复启动幂等，停止后不残留循环任务。"""
    runtime = await _runtime(tmp_path)
    try:
        driver = PersistentTaskDriver(runtime, RuntimeTaskHost(runtime), poll_interval_s=0.02)
        driver.start()
        first_loop = driver._loop_task
        assert first_loop is not None and not first_loop.done()

        driver.start()  # 幂等：不得造出第二个循环
        assert driver._loop_task is first_loop
        assert len(_loop_tasks()) == 1

        await driver.stop()
        assert driver._loop_task is None
        assert not _loop_tasks(), "停止后不得残留驱动循环"

        driver.start()
        second_loop = driver._loop_task
        assert second_loop is not None and second_loop is not first_loop and not second_loop.done()
        assert len(_loop_tasks()) == 1

        await driver.stop()
        await asyncio.sleep(0)
        assert driver._loop_task is None
        assert not _loop_tasks()
    finally:
        await runtime.close()


async def test_r201_t06_driver_degrades_without_notification_service(tmp_path: Path) -> None:
    """通知服务不存在时驱动按既有降级行为工作：不注册回写槽、通知恢复为空、启动停止正常。"""
    runtime = await _runtime(tmp_path)
    try:
        runtime.notifications = None
        driver = PersistentTaskDriver(runtime, RuntimeTaskHost(runtime), poll_interval_s=0.02)
        assert await driver._recover_task_notifications() == {}

        driver.start()
        await asyncio.sleep(0.05)
        assert driver._loop_task is not None and not driver._loop_task.done()
        await driver.stop()
        assert driver._loop_task is None
        assert not _loop_tasks()
    finally:
        await runtime.close()


def test_r201_t07_repeated_lifespan_cycles_do_not_duplicate_driver_or_sink(
    tmp_path: Path,
) -> None:
    """默认驱动配置下重复进入/退出 API lifespan：每轮一个新驱动、无残留循环、回写槽仍单一生效。"""
    settings = _settings(tmp_path, task_driver=True)
    runtime = asyncio.run(_runtime(tmp_path, task_driver=True))
    app = create_app(settings, runtime=runtime)

    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert runtime.lifecycle.state is LifecycleState.RUNNING
        first_driver = _registered_driver(runtime)
        assert first_driver._loop_task is not None and not first_driver._loop_task.done()
        assert runtime.notifications is not None
        assert callable(runtime.notifications._notify_state_sink)
        assert runtime.lifecycle.service_names.count("task-driver") == 1
    assert runtime.lifecycle.state is LifecycleState.STOPPED
    assert first_driver._loop_task is None, "退出 lifespan 后驱动循环必须已停止"

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert runtime.lifecycle.state is LifecycleState.RUNNING
        second_driver = _registered_driver(runtime)
        assert second_driver is not first_driver, "重新进入 lifespan 应登记新的驱动实例"
        assert second_driver._loop_task is not None and not second_driver._loop_task.done()
        assert runtime.lifecycle.service_names.count("task-driver") == 1
    assert runtime.lifecycle.state is LifecycleState.STOPPED
    assert second_driver._loop_task is None

    # 回写槽仍只生效一次（单槽位被最新驱动覆盖，不是叠加多个回调）。
    notifications = runtime.notifications
    assert notifications is not None
    sink = notifications._notify_state_sink
    assert callable(sink)


@pytest.mark.parametrize("failed_phase", ["settlements", "notifications"])
async def test_startup_recovery_retries_after_failure_without_blocking_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_phase: str
) -> None:
    runtime = await _runtime(tmp_path)
    try:
        runtime.unified_tasks.create(
            TASK_ID, "恢复重试", "失败后补通知", workspace=str(tmp_path), session_id="recovery"
        )
        runtime.unified_tasks.complete(TASK_ID, TaskVerification(verified=True, reason="done"))
        runtime.unified_tasks.set_notify_state(TASK_ID, "pending", reason="crash window")
        driver = PersistentTaskDriver(runtime, RuntimeTaskHost(runtime), poll_interval_s=0.02)
        calls = {"settlements": 0, "notifications": 0, "sweep": 0}
        scan_recovery_counts: list[tuple[int, int]] = []
        recover_settlements = driver._recover_terminal_settlements
        recover_notifications = driver._recover_task_notifications
        sweep_once = driver.sweep_once

        async def settlements() -> dict[str, int]:
            calls["settlements"] += 1
            if failed_phase == "settlements" and calls["settlements"] == 1:
                raise OSError("transient settlement failure")
            return await recover_settlements()

        async def notifications() -> dict[str, int]:
            calls["notifications"] += 1
            if failed_phase == "notifications" and calls["notifications"] == 1:
                raise OSError("transient notification failure")
            return await recover_notifications()

        async def sweep() -> list[str]:
            calls["sweep"] += 1
            # Assert this outside the background loop, which deliberately catches exceptions.
            scan_recovery_counts.append((calls["settlements"], calls["notifications"]))
            return await sweep_once()

        monkeypatch.setattr(driver, "_recover_terminal_settlements", settlements)
        monkeypatch.setattr(driver, "_recover_task_notifications", notifications)
        monkeypatch.setattr(driver, "sweep_once", sweep)
        driver.start()
        try:
            await _wait_until(
                lambda: calls[failed_phase] >= 2 and driver._notify_recovered,
                what="successful recovery after transient failure",
                limit_s=1,
            )
            assert calls["sweep"] >= 1
            assert scan_recovery_counts[0] == (1, 1)
            counts_after_recovery = (calls["settlements"], calls["notifications"])
            await _wait_until(lambda: calls["sweep"] >= 4, what="normal scans continue")
            assert (calls["settlements"], calls["notifications"]) == counts_after_recovery
            notices = runtime.notifications.list_for_task(TASK_ID)
            assert [item.type for item in notices] == [NoticeType.TASK_COMPLETED]
            assert runtime.unified_tasks.get(TASK_ID).notify_state != "pending"
        finally:
            await driver.stop()
        assert not _loop_tasks()
    finally:
        await runtime.close()


@pytest.mark.parametrize("legacy_pending", [False, True], ids=["marker", "legacy"])
@pytest.mark.parametrize("failed_phase", ["permissions", "clear_marker"])
async def test_startup_recovery_retries_real_settlement_failure_without_blocking_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    legacy_pending: bool,
    failed_phase: str,
) -> None:
    """Real recovery may return normally with pending work; do not latch success."""
    runtime = await _runtime(tmp_path)
    first_scan = asyncio.Event()
    release_scan = asyncio.Event()
    try:
        tasks = runtime.unified_tasks
        tasks.create(TASK_ID, "结算恢复", "真实下层首次失败", workspace=str(tmp_path))
        tasks.complete(TASK_ID, TaskVerification(verified=True, reason="done"))
        tasks.set_notify_state(TASK_ID, "pending", reason="crash window")
        if legacy_pending:
            tasks.set_settlement_pending(TASK_ID, False, reason="legacy record fixture")
        approvals = runtime.approvals
        assert approvals is not None
        settle = approvals.cancel_for_task_settlement
        set_pending = tasks.set_settlement_pending
        calls = {"permissions": 0, "clear_marker": 0, "sweep": 0}

        async def settle_with_failure(*args: object, **kwargs: object) -> object:
            calls["permissions"] += 1
            if failed_phase == "permissions" and calls["permissions"] == 1:
                raise OSError("transient permission settlement failure")
            return await settle(*args, **kwargs)

        def set_pending_with_failure(task_id: str, pending: bool, **kwargs: object) -> object:
            if not pending:
                calls["clear_marker"] += 1
                if failed_phase == "clear_marker" and calls["clear_marker"] == 1:
                    raise OSError("transient marker persistence failure")
            return set_pending(task_id, pending, **kwargs)

        monkeypatch.setattr(approvals, "cancel_for_task_settlement", settle_with_failure)
        monkeypatch.setattr(tasks, "set_settlement_pending", set_pending_with_failure)
        driver = PersistentTaskDriver(runtime, RuntimeTaskHost(runtime), poll_interval_s=0.02)
        sweep_once = driver.sweep_once

        async def sweep() -> list[str]:
            calls["sweep"] += 1
            if calls["sweep"] == 1:
                first_scan.set()
                await release_scan.wait()
            return await sweep_once()

        monkeypatch.setattr(driver, "sweep_once", sweep)
        driver.start()
        try:
            await asyncio.wait_for(first_scan.wait(), timeout=1)
            # Assert outside the catch-all recovery loop, at a deterministic barrier.
            assert not driver._notify_recovered
            assert tasks.get(TASK_ID).settlement_pending
            assert tasks.get(TASK_ID).status.value == "completed"
            assert len(runtime.notifications.list_for_task(TASK_ID)) == 1
            release_scan.set()
            await _wait_until(
                lambda: driver._notify_recovered and not tasks.get(TASK_ID).settlement_pending,
                what="real pending settlement recovered without restarting driver",
                limit_s=1,
            )
            assert calls["permissions"] == 2
            settled_counts = (calls["permissions"], calls["clear_marker"])
            await _wait_until(lambda: calls["sweep"] >= 4, what="normal scans continue")
            assert (calls["permissions"], calls["clear_marker"]) == settled_counts
            assert [notice.type for notice in runtime.notifications.list_for_task(TASK_ID)] == [
                NoticeType.TASK_COMPLETED
            ]
            assert tasks.get(TASK_ID).status.value == "completed"
        finally:
            release_scan.set()
            await driver.stop()
        assert not _loop_tasks()
    finally:
        await runtime.close()
