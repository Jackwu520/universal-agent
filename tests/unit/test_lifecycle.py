"""统一生命周期管理器（platform/bootstrap/lifecycle.py）的行为测试。

覆盖验收 T02-06 关心的确定性性质：重复启动不叠加后台循环、启动失败清理已启动
组件、先拒收新任务再按阶段停止、单个组件异常不阻断收尾、状态机拒绝非法操作。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from universal_agent.platform.bootstrap.lifecycle import (
    LifecycleError,
    LifecycleState,
    RuntimeLifecycle,
    ServicePhase,
)


def _recording_service(
    events: list[str],
    name: str,
    phase: ServicePhase,
    *,
    fail_start: bool = False,
    fail_stop: bool = False,
    fail_begin: bool = False,
) -> tuple[Callable[[], None], Callable[[], Awaitable[None]], Callable[[], None]]:
    def start() -> None:
        events.append(f"start:{name}")
        if fail_start:
            raise RuntimeError(f"start failed: {name}")

    async def stop() -> None:
        events.append(f"stop:{name}")
        if fail_stop:
            raise RuntimeError(f"stop failed: {name}")

    def begin_shutdown() -> None:
        events.append(f"begin:{name}")
        if fail_begin:
            raise RuntimeError(f"begin failed: {name}")

    return start, stop, begin_shutdown


async def test_start_and_stop_are_idempotent() -> None:
    events: list[str] = []
    lifecycle = RuntimeLifecycle()
    start, stop, _begin = _recording_service(events, "reminders", ServicePhase.EVENT_PRODUCER)
    lifecycle.register("reminders", ServicePhase.EVENT_PRODUCER, start=start, stop=stop)
    assert lifecycle.state is LifecycleState.IDLE

    await lifecycle.start()
    await lifecycle.start()  # 重复启动不得再造第二个循环
    assert lifecycle.state is LifecycleState.RUNNING
    assert lifecycle.started is True
    assert events == ["start:reminders"]

    await lifecycle.stop()
    await lifecycle.stop()  # 重复停止幂等
    assert lifecycle.state is LifecycleState.STOPPED
    assert lifecycle.started is False
    assert events == ["start:reminders", "stop:reminders"]


async def test_begin_shutdown_precedes_all_stops_and_phase_order_determines_stops() -> None:
    events: list[str] = []
    lifecycle = RuntimeLifecycle()
    # 故意先登记任务执行（后停），再登记事件生产（先停），验证按阶段而非登记顺序。
    for name, phase in (
        ("driver", ServicePhase.TASK_EXECUTION),
        ("reminders", ServicePhase.EVENT_PRODUCER),
    ):
        start, stop, begin = _recording_service(events, name, phase)
        lifecycle.register(name, phase, start=start, stop=stop, begin_shutdown=begin)

    await lifecycle.start()
    await lifecycle.stop()

    begins = [e for e in events if e.startswith("begin:")]
    stops = [e for e in events if e.startswith("stop:")]
    assert begins == ["begin:driver", "begin:reminders"]
    assert all(events.index(b) < events.index(s) for b in begins for s in stops)
    assert stops == ["stop:reminders", "stop:driver"]


async def test_register_rules_and_illegal_transitions() -> None:
    events: list[str] = []
    lifecycle = RuntimeLifecycle()
    start, stop, _ = _recording_service(events, "a", ServicePhase.EVENT_PRODUCER)
    lifecycle.register("a", ServicePhase.EVENT_PRODUCER, start=start, stop=stop)
    with pytest.raises(LifecycleError, match="already registered"):
        lifecycle.register("a", ServicePhase.EVENT_PRODUCER, start=start, stop=stop)

    await lifecycle.start()
    assert lifecycle.service_names == ("a",)
    with pytest.raises(LifecycleError, match="cannot register"):
        lifecycle.register("b", ServicePhase.TASK_EXECUTION, start=start, stop=stop)

    await lifecycle.stop()
    with pytest.raises(LifecycleError, match="cannot register"):
        lifecycle.register("c", ServicePhase.TASK_EXECUTION, start=start, stop=stop)
    with pytest.raises(LifecycleError, match="cannot start"):
        await lifecycle.start()


async def test_start_failure_stops_already_started_services_and_marks_failed() -> None:
    events: list[str] = []
    lifecycle = RuntimeLifecycle()
    start_a, stop_a, _ = _recording_service(events, "a", ServicePhase.EVENT_PRODUCER)
    start_b, stop_b, _ = _recording_service(
        events, "b", ServicePhase.TASK_EXECUTION, fail_start=True
    )
    lifecycle.register("a", ServicePhase.EVENT_PRODUCER, start=start_a, stop=stop_a)
    lifecycle.register("b", ServicePhase.TASK_EXECUTION, start=start_b, stop=stop_b)

    with pytest.raises(RuntimeError, match="start failed: b"):
        await lifecycle.start()

    assert lifecycle.state is LifecycleState.FAILED
    # 已启动的 a 必须被收掉；失败者 b 的 stop 不应被调用。
    assert events == ["start:a", "start:b", "stop:a"]
    with pytest.raises(LifecycleError, match="cannot start"):
        await lifecycle.start()

    # 失败路径已清理过，后续 stop() 只把状态钉到终态，不再重复停组件。
    await lifecycle.stop()
    assert lifecycle.state is LifecycleState.STOPPED
    assert events == ["start:a", "start:b", "stop:a"]


async def test_stop_isolates_errors_from_begin_shutdown_and_stop() -> None:
    events: list[str] = []
    lifecycle = RuntimeLifecycle()
    start_a, stop_a, begin_a = _recording_service(
        events,
        "a",
        ServicePhase.EVENT_PRODUCER,
        fail_stop=True,
        fail_begin=True,
    )
    start_b, stop_b, begin_b = _recording_service(events, "b", ServicePhase.TASK_EXECUTION)
    lifecycle.register(
        "a", ServicePhase.EVENT_PRODUCER, start=start_a, stop=stop_a, begin_shutdown=begin_a
    )
    lifecycle.register(
        "b", ServicePhase.TASK_EXECUTION, start=start_b, stop=stop_b, begin_shutdown=begin_b
    )

    await lifecycle.start()
    await lifecycle.stop()

    assert lifecycle.state is LifecycleState.STOPPED
    # a 的 begin/stop 抛错都不能阻断 b 的收尾。
    assert "begin:b" in events
    assert "stop:b" in events
    assert events.index("stop:a") < events.index("stop:b")


async def test_stop_without_start_marks_stopped_and_rejects_start() -> None:
    lifecycle = RuntimeLifecycle()
    await lifecycle.stop()
    assert lifecycle.state is LifecycleState.STOPPED
    with pytest.raises(LifecycleError):
        await lifecycle.start()
