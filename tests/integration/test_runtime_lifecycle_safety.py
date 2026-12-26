"""生命周期与资源治理回归（UA-STABLE-02A）。

用真实 `Runtime.create()` / `Runtime.agent()` / `Runtime.close()` 调用路径证明：
- B1：取消回调的所有权与生命周期（注册/释放/替换/关闭/异常退出）。
- B3：`Runtime.close()` 幂等、逐项释放不互相阻断、关闭后不残留后台任务。
- B2：`Runtime.create()` 初始化中途失败时释放已创建资源，保留原始异常。
"""

from __future__ import annotations

import asyncio
import gc
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.bootstrap import application as application_module
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.kernel.cancel import CancelCause
from universal_agent.kernel.task import TaskActor
from universal_agent.mcp.client import McpStdioClient
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.notification.service import NotificationService
from universal_agent.security.permission import PermissionMode
from universal_agent.subagent.tools import SubagentRequest

SELECTION = ModelSelection(provider="fake", model="m")


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    data = tmp_path / ".ua"
    base = Settings(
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
    return base.model_copy(update=overrides) if overrides else base


def _registry() -> LlmRegistry:
    registry = LlmRegistry()
    registry.register(FakeLlm([text_stream("ok")]), name="fake", make_default=SELECTION)
    return registry


async def _runtime(tmp_path: Path, **overrides: object) -> Runtime:
    return await Runtime.create(_settings(tmp_path, **overrides), llm=_registry())


def _controls(runtime: Runtime) -> dict[str, object]:
    """取消回调表的只读快照（测试直接观察服务内部注册表）。"""
    return dict(runtime.unified_tasks._cancel_callbacks)


# —— B1：取消回调生命周期 ——


async def test_register_control_cancels_registered_agent(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    try:
        log = await runtime.new_session(title="control")
        session_id = str(log.session_id)
        agent = runtime.agent(log)
        assert session_id in _controls(runtime)

        task = runtime.unified_tasks.create(
            "control-1", "控制任务", "观察取消", session_id=session_id, actor=TaskActor.USER
        )
        runtime.unified_tasks.cancel(task.id, reason="user stop")

        assert agent.cancel_token.cancelled is True
        assert agent.cancel_token.cause is CancelCause.USER
        assert agent.cancel_token.reason == "user stop"
    finally:
        await runtime.close()


async def test_released_agent_control_cannot_affect_tasks(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    try:
        log = await runtime.new_session(title="replace")
        session_id = str(log.session_id)
        old_agent = runtime.agent(log)
        old_control = _controls(runtime)[session_id]

        new_agent = runtime.agent(log)
        new_control = _controls(runtime)[session_id]
        assert new_control is not old_control

        # 旧回调即便被外部持有并调用，也不得再影响当前通道（旧 Agent 已失去控制权）。
        old_control(session_id, "stale cancel")  # type: ignore[operator]
        assert old_agent.cancel_token.cancelled is False
        assert new_agent.cancel_token.cancelled is False

        # 旧 Agent 释放不得误删新 Agent 的有效回调。
        assert runtime.release_agent_control(session_id, old_agent) is False
        del old_agent
        gc.collect()
        assert _controls(runtime).get(session_id) is new_control

        task = runtime.unified_tasks.create(
            "replace-1", "替换后任务", "观察新通道", session_id=session_id, actor=TaskActor.USER
        )
        runtime.unified_tasks.cancel(task.id, reason="new channel works")
        assert new_agent.cancel_token.cancelled is True
        assert new_agent.cancel_token.reason == "new channel works"
    finally:
        await runtime.close()


async def test_repeated_agent_create_and_release_keeps_control_table_bounded(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path)
    try:
        # 同会话反复替换：回调表始终只有一条，不累积。
        log = await runtime.new_session(title="same-session")
        session_id = str(log.session_id)
        for _ in range(10):
            agent = runtime.agent(log)
            assert len(_controls(runtime)) == 1
            del agent
            gc.collect()
        assert _controls(runtime) == {}
        live = runtime.agent(log)
        assert set(_controls(runtime)) == {session_id}

        # 不同会话创建后自然释放（模拟被淘汰/删除的常驻 Agent）：表条目回落。
        for index in range(10):
            other = await runtime.new_session(title=f"s-{index}")
            agent = runtime.agent(other)
            rid = str(other.session_id)
            assert rid in _controls(runtime)
            del agent
            del other
            gc.collect()
            assert rid not in _controls(runtime)
        assert set(_controls(runtime)) == {session_id}
        assert live is not None
    finally:
        await runtime.close()


async def test_double_release_is_idempotent(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    try:
        log = await runtime.new_session(title="idempotent")
        session_id = str(log.session_id)
        agent = runtime.agent(log)
        assert runtime.release_agent_control(session_id, agent) is True
        assert session_id not in _controls(runtime)
        # 重复释放：返回 False，且不抛异常。
        assert runtime.release_agent_control(session_id, agent) is False
        # 释放后 Agent 仍在，但取消通道已注销，任务取消不会命中旧回调。
        task = runtime.unified_tasks.create(
            "idem-1", "幂等任务", "观察", session_id=session_id, actor=TaskActor.USER
        )
        runtime.unified_tasks.cancel(task.id, reason="no channel")
        assert agent.cancel_token.cancelled is False
    finally:
        await runtime.close()


async def test_subagent_control_released_when_run_finishes(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    try:
        parent = await runtime.new_session(title="parent")
        spawner = runtime._make_spawner(
            parent,
            None,
            PermissionMode.ALLOW,
            registry=runtime.tools,
            profile="default",
        )
        result = await spawner(
            SubagentRequest(
                prompt="只回一句话",
                title="子任务",
                parent_session=str(parent.session_id),
                turn=1,
            ),
            None,
        )
        assert result.session_id
        assert result.session_id not in _controls(runtime)
        assert str(parent.session_id) not in _controls(runtime)
    finally:
        await runtime.close()


async def test_close_clears_all_controls_even_on_exception_exit(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    log = await runtime.new_session(title="shutdown")
    session_id = str(log.session_id)
    runtime.agent(log)
    runtime.unified_tasks.register_control("manual", lambda _sid, _reason: None)
    try:
        raise RuntimeError("simulated crash")
    except RuntimeError:
        pass
    finally:
        await runtime.close()
    assert _controls(runtime) == {}
    # 重复关闭幂等。
    await runtime.close()
    assert _controls(runtime) == {}
    assert session_id not in _controls(runtime)


# —— B3：Runtime.close 幂等 / 异常隔离 / 释放残留任务 ——


async def test_close_is_idempotent_and_releases_each_resource_once(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    calls = {"store": 0, "llm": 0}
    store_close = runtime.store.close

    async def counting_store_close() -> None:
        calls["store"] += 1
        await store_close()

    llm_close = runtime.llm.aclose

    async def counting_llm_close() -> None:
        calls["llm"] += 1
        await llm_close()

    runtime.store.close = counting_store_close  # type: ignore[method-assign]
    runtime.llm.aclose = counting_llm_close  # type: ignore[method-assign]

    await runtime.close()
    await runtime.close()

    assert calls == {"store": 1, "llm": 1}


async def test_close_releases_voice_engines_once_and_isolates_errors(tmp_path: Path) -> None:
    """F-19：Runtime.close 调 voice.close()，释放懒加载引擎；单个引擎关闭失败不阻断其余。"""
    runtime = await _runtime(tmp_path)
    voice = runtime.voice
    assert voice is not None
    closed: list[str] = []

    class _Engine:
        def __init__(self, name: str, *, fail: bool = False) -> None:
            self.name = name
            self.fail = fail

        def close(self) -> None:
            closed.append(self.name)
            if self.fail:
                raise RuntimeError("engine close failed")

    voice._asr = _Engine("asr")  # type: ignore[assignment]
    voice._tts = _Engine("tts", fail=True)  # type: ignore[assignment]

    await runtime.close()
    await runtime.close()

    assert voice.closed is True
    assert voice._asr is None and voice._tts is None
    assert closed == ["asr", "tts"]


async def test_concurrent_close_waits_for_inflight_cleanup(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = {"store": 0}
    store_close = runtime.store.close

    async def blocking_store_close() -> None:
        calls["store"] += 1
        entered.set()
        await release.wait()
        await store_close()

    runtime.store.close = blocking_store_close  # type: ignore[method-assign]

    first = asyncio.create_task(runtime.close())
    second: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        second = asyncio.create_task(runtime.close())
        await asyncio.sleep(0)
        assert not second.done(), "第二个 close 必须等待首个清理完成"
    finally:
        release.set()
        waiters = [first] + ([second] if second is not None else [])
        await asyncio.gather(*waiters, return_exceptions=True)

    assert calls["store"] == 1
    await runtime.close()
    assert calls["store"] == 1


async def test_cancelled_first_close_still_releases_store_once(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()
    store_closed = asyncio.Event()
    calls = {"llm": 0, "store": 0}
    llm_close = runtime.llm.aclose
    store_close = runtime.store.close

    async def blocking_llm_close() -> None:
        calls["llm"] += 1
        entered.set()
        await release.wait()
        await llm_close()

    async def counting_store_close() -> None:
        calls["store"] += 1
        store_closed.set()
        await store_close()

    runtime.llm.aclose = blocking_llm_close  # type: ignore[method-assign]
    runtime.store.close = counting_store_close  # type: ignore[method-assign]

    first = asyncio.create_task(runtime.close())
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not store_closed.is_set()
    finally:
        release.set()

    # 调用方取消等待后，底层清理仍继续；无需新的 close() 也会关闭 Store。
    await asyncio.wait_for(store_closed.wait(), timeout=10)
    await runtime.close()
    assert calls == {"llm": 1, "store": 1}


async def test_close_isolates_cleanup_errors_and_keeps_releasing(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    released = {"store": False}

    async def boom() -> None:
        raise RuntimeError("llm close failed")

    runtime.llm.aclose = boom  # type: ignore[method-assign]

    def broken_home_close() -> None:
        raise RuntimeError("home close failed")

    runtime.home_store = SimpleNamespace(close=broken_home_close)

    store_close = runtime.store.close

    async def mark_store_closed() -> None:
        released["store"] = True
        await store_close()

    runtime.store.close = mark_store_closed  # type: ignore[method-assign]

    # 收尾路径不允许因单个资源抛错中断，也不应把清理异常抛给调用方。
    await runtime.close()
    assert released["store"] is True


async def test_close_stops_pending_timers(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    runtime.timers.start("countdown", 3600, label="long countdown")
    assert runtime.timers.list_timers()

    await runtime.close()
    await asyncio.sleep(0)

    assert runtime.timers.list_timers() == []
    leftovers = [task for task in asyncio.all_tasks() if "_run_countdown" in repr(task.get_coro())]
    assert leftovers == []


async def test_close_cancels_in_flight_notice_tasks(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def waiter() -> None:
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    runtime._spawn_notice_task(waiter())
    await started.wait()

    await runtime.close()
    await asyncio.sleep(0)

    assert cancelled.is_set()
    assert not runtime._notice_tasks


# —— B2：Runtime.create 初始化中途失败/取消时的资源回收 ——

MCP_SERVER = Path(__file__).parents[1] / "fixtures" / "mcp_echo_server.py"


def _mcp_settings(tmp_path: Path, **overrides: object) -> dict[str, object]:
    servers = tmp_path / "mcp.json"
    servers.write_text(
        json.dumps(
            {
                "servers": [
                    {
                        "name": "echo",
                        "command": [sys.executable, str(MCP_SERVER)],
                        "enabled": True,
                        "prefix": "t",
                        "timeout_s": 20,
                        "world": "mobile",
                        "danger_by_tool": {"echo": "read", "picture": "read"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    payload: dict[str, object] = {
        "mcp_servers_file": servers,
        "allow_external_tools": True,
    }
    payload.update(overrides)
    return payload


def _track_mcp_starts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[McpStdioClient, Any]]:
    started: list[tuple[McpStdioClient, Any]] = []
    real = application_module.load_mcp_server

    async def tracking(spec: Any, **kwargs: Any) -> Any:
        client, definitions = await real(spec, **kwargs)
        started.append((client, client._proc))
        return client, definitions

    monkeypatch.setattr(application_module, "load_mcp_server", tracking)
    return started


async def test_create_failure_after_mcp_start_closes_child_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = _track_mcp_starts(monkeypatch)
    settings = _settings(tmp_path, **_mcp_settings(tmp_path, web_provider="bogus"))

    with pytest.raises(ValueError, match="unknown UA_WEB_PROVIDER"):
        await Runtime.create(settings, llm=_registry())

    assert len(started) == 1
    client, proc = started[0]
    assert proc is not None
    assert proc.returncode is not None, "已启动的 MCP 子进程必须在启动失败时被回收"
    assert client._proc is None


async def test_create_failure_after_runtime_built_closes_owned_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = _track_mcp_starts(monkeypatch)

    async def broken_recover(self: NotificationService) -> dict[str, int]:
        raise RuntimeError("notification recover exploded")

    monkeypatch.setattr(NotificationService, "recover", broken_recover)
    settings = _settings(tmp_path, **_mcp_settings(tmp_path))

    with pytest.raises(RuntimeError, match="notification recover exploded"):
        await Runtime.create(settings, llm=_registry())

    assert len(started) == 1
    client, proc = started[0]
    assert proc is not None
    assert proc.returncode is not None
    assert client._proc is None


async def test_create_failure_does_not_close_caller_shared_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = _registry()
    aclose_calls = {"count": 0}
    original_aclose = registry.aclose

    async def counting_aclose() -> None:
        aclose_calls["count"] += 1
        await original_aclose()

    registry.aclose = counting_aclose  # type: ignore[method-assign]

    # 失败点在 Runtime 构造之前（MCP 启动之后）。
    settings = _settings(tmp_path, **_mcp_settings(tmp_path, web_provider="bogus"))
    with pytest.raises(ValueError, match="unknown UA_WEB_PROVIDER"):
        await Runtime.create(settings, llm=registry)
    assert aclose_calls["count"] == 0

    # 失败点在 Runtime 构造之后。
    async def broken_recover(self: NotificationService) -> dict[str, int]:
        raise RuntimeError("recover failed")

    monkeypatch.setattr(NotificationService, "recover", broken_recover)
    settings = _settings(tmp_path, **_mcp_settings(tmp_path))
    with pytest.raises(RuntimeError, match="recover failed"):
        await Runtime.create(settings, llm=registry)
    assert aclose_calls["count"] == 0


async def test_create_failure_cleanup_error_does_not_mask_original_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = _track_mcp_starts(monkeypatch)

    from universal_agent.session.store import JsonlStore

    def broken_store_close(self: JsonlStore) -> None:
        raise RuntimeError("store close exploded")

    monkeypatch.setattr(JsonlStore, "close", broken_store_close)
    settings = _settings(tmp_path, **_mcp_settings(tmp_path, web_provider="bogus"))

    with pytest.raises(ValueError, match="unknown UA_WEB_PROVIDER"):
        await Runtime.create(settings, llm=_registry())

    # 清理阶段 store.close 抛错不能掩盖原始启动异常，也不能阻断更早登记资源的释放。
    assert len(started) == 1
    client, proc = started[0]
    assert proc is not None
    assert proc.returncode is not None
    assert client._proc is None


async def test_create_cancelled_while_starting_releases_started_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = _track_mcp_starts(monkeypatch)
    entered = asyncio.Event()

    async def blocking_recover(self: NotificationService) -> dict[str, int]:
        entered.set()
        await asyncio.sleep(3600)
        return {}

    monkeypatch.setattr(NotificationService, "recover", blocking_recover)
    settings = _settings(tmp_path, **_mcp_settings(tmp_path))

    task = asyncio.create_task(Runtime.create(settings, llm=_registry()))
    await asyncio.wait_for(entered.wait(), timeout=20)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(started) == 1
    client, proc = started[0]
    assert proc is not None
    assert proc.returncode is not None
    assert client._proc is None


async def test_close_terminates_mcp_child_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = _track_mcp_starts(monkeypatch)
    settings = _settings(tmp_path, **_mcp_settings(tmp_path))

    runtime = await Runtime.create(settings, llm=_registry())
    assert len(started) == 1
    client, proc = started[0]
    assert proc is not None
    assert proc.returncode is None, "子进程在 Runtime 存活期间应仍在运行"

    await runtime.close()
    assert proc.returncode is not None, "Runtime.close() 必须回收 record 持有的 MCP 子进程"
    assert client._proc is None
    await runtime.close()
