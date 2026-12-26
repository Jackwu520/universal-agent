"""B5（05-01）后台子代理与统一任务 task_id 绑定回归测试。

验证 `task(mode=background, readonly=true)` 提交时：
- 唯一活动统一任务存在 → 运行记录携带真实 task_id，任务取消结算能命中并停止子代理；
- 暂停/阻塞/被替代（同会话多活动任务）→ 不绑定，避免误绑到旧任务；
- 无统一任务/服务袋缺失/服务异常 → 保持原后台提交路径（task_id=None）；
- 同任务存在 UNKNOWN 旧运行 → 拒绝重派；取消结算幂等且只命中匹配任务。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from fakes.product_kit import runtime_for
from universal_agent.kernel.cancel import CancelToken
from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.task import TaskActor, TaskSource, TaskVerification
from universal_agent.security.permission import PermissionMode
from universal_agent.subagent.runs import (
    SubagentRunRegistry,
    SubagentRunState,
)
from universal_agent.subagent.tools import SubagentResult, TaskArgs, build_task_tool
from universal_agent.task.rounds import finalize_task_terminal
from universal_agent.task.service import UnifiedTaskService
from universal_agent.tool.types import ToolContext

START = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
TOOL = build_task_tool()


def _service(tmp_path: Path, clock: FrozenClock | None = None) -> UnifiedTaskService:
    return UnifiedTaskService(tmp_path / "unified_tasks.json", clock=clock or FrozenClock(START))


def _ctx(session_id: str, services: dict[str, object]) -> ToolContext:
    return ToolContext(session_id=session_id, turn=1, step=1, services=services)


def _spawner(
    started: asyncio.Event | None = None,
) -> tuple[Callable[[Any, CancelToken], Awaitable[Any]], list[Any]]:
    calls: list[Any] = []

    async def spawn(request: Any, token: CancelToken | None) -> Any:
        calls.append(request)
        if started is not None:
            started.set()
        if token is not None:
            await token.wait()
        return _spawn_result()

    return spawn, calls


def _spawn_result() -> SubagentResult:
    return SubagentResult(
        session_id="child",
        text="done",
        reason="cancelled",
        steps=0,
    )


async def _submit_background(ctx: ToolContext) -> dict[str, Any]:
    outcome = await TOOL.handler(
        ctx,
        TaskArgs(
            description="后台调研",
            prompt="只读调查",
            readonly=True,
            mode="background",
        ),
    )
    assert outcome.is_error is False, outcome.content
    return cast(dict[str, Any], outcome.value)


async def test_background_subagent_records_active_task_id_and_cancel_hits(tmp_path: Path) -> None:
    """活动统一任务：记录携带真实 task_id，cancel_for_task 命中并转 CANCELLED。"""
    svc = _service(tmp_path)
    svc.create("t1", "任务", "完成", actor=TaskActor.USER, session_id="s1")
    svc.activate_for_session("t1", "s1")
    registry = SubagentRunRegistry()
    started = asyncio.Event()
    spawner, calls = _spawner(started)
    ctx = _ctx(
        "s1",
        {"subagent": spawner, "subagent_runs": registry, "unified_task": svc},
    )

    value = await _submit_background(ctx)
    run_id = str(value["run_id"])
    await asyncio.wait_for(started.wait(), 2.0)
    record = registry.get(run_id)
    assert record is not None
    assert record.task_id == "t1"
    assert calls, "后台运行必须真实进入子代理 spawner"

    settlement = registry.cancel_for_task("t1")
    assert settlement["cancelled"] == [run_id]
    results = await registry.wait([run_id], timeout_s=2)
    assert results and results[0].state is SubagentRunState.CANCELLED


async def test_parent_task_cancel_settlement_stops_background_subagent(tmp_path: Path) -> None:
    """经审批/授权统一结算入口取消任务，子代理运行被级联停止。"""
    runtime, _ = await runtime_for(tmp_path, [], permission=PermissionMode.ALLOW)
    try:
        svc = runtime.unified_tasks
        log = await runtime.new_session(title="父会话")
        session_id = str(log.session_id)
        svc.create("t-cancel", "取消任务", "完成", actor=TaskActor.USER, session_id=session_id)
        svc.activate_for_session("t-cancel", session_id)
        registry = runtime.subagent_runs
        started = asyncio.Event()
        spawner, _ = _spawner(started)
        ctx = _ctx(
            session_id,
            {"subagent": spawner, "subagent_runs": registry, "unified_task": svc},
        )

        value = await _submit_background(ctx)
        run_id = str(value["run_id"])
        await asyncio.wait_for(started.wait(), 2.0)
        record = registry.get(run_id)
        assert record is not None and record.task_id == "t-cancel"

        settlement = await runtime.approvals.cancel_for_task_settlement(
            "t-cancel",
            reason="用户取消",
            actor="user",
            subagent_runs=registry,
        )
        subagents = settlement["subagents"]
        assert isinstance(subagents, dict)
        assert subagents["cancelled"] == [run_id]
        results = await registry.wait([run_id], timeout_s=2)
        assert results and results[0].state is SubagentRunState.CANCELLED
    finally:
        await runtime.close()


async def test_terminal_settlement_cancels_child_task_and_background_subagent(
    tmp_path: Path,
) -> None:
    """终态结算（父子任务）：父任务完成结算级联取消子任务，并停止父任务后台子代理。"""
    runtime, _ = await runtime_for(tmp_path, [], permission=PermissionMode.ALLOW)
    try:
        svc = runtime.unified_tasks
        log = await runtime.new_session(title="父会话")
        session_id = str(log.session_id)
        svc.create("t-parent", "父任务", "完成", actor=TaskActor.USER, session_id=session_id)
        svc.activate_for_session("t-parent", session_id)
        svc.create(
            "t-child",
            "子任务",
            "子目标",
            actor=TaskActor.SYSTEM,
            source=TaskSource.SUBAGENT,
            parent_id="t-parent",
            session_id="child-session",
        )
        registry = runtime.subagent_runs
        started = asyncio.Event()
        spawner, _ = _spawner(started)
        ctx = _ctx(
            session_id,
            {"subagent": spawner, "subagent_runs": registry, "unified_task": svc},
        )

        value = await _submit_background(ctx)
        run_id = str(value["run_id"])
        await asyncio.wait_for(started.wait(), 2.0)
        record = registry.get(run_id)
        assert record is not None and record.task_id == "t-parent"

        report = await finalize_task_terminal(
            runtime,
            "t-parent",
            TaskVerification(verified=True, reason="父任务核验通过", source=TaskActor.SYSTEM),
            session_id=session_id,
        )
        assert report.ran
        assert svc.get("t-parent").status.value == "completed"
        assert svc.get("t-child").status.value == "cancelled"
        results = await registry.wait([run_id], timeout_s=2)
        assert results and results[0].state is SubagentRunState.CANCELLED
    finally:
        await runtime.close()


async def test_pending_task_is_not_bound(tmp_path: Path) -> None:
    """PENDING（未授权/未激活）任务不是活动任务，不得被后台子代理绑定。"""
    svc = _service(tmp_path)
    task = svc.create(
        "p1",
        "待定任务",
        "未授权",
        actor=TaskActor.MODEL,
        source=TaskSource.MODEL,
        session_id="s1",
    )
    assert task.status.value == "pending"
    registry = SubagentRunRegistry()
    spawner, _ = _spawner()
    ctx = _ctx(
        "s1",
        {"subagent": spawner, "subagent_runs": registry, "unified_task": svc},
    )
    value = await _submit_background(ctx)
    record = registry.get(str(value["run_id"]))
    assert record is not None and record.task_id is None
    await registry.shutdown()


async def test_paused_task_is_not_bound(tmp_path: Path) -> None:
    """暂停中的统一任务不得绑定后台子代理。"""
    svc = _service(tmp_path)
    svc.create("t1", "任务", "完成", actor=TaskActor.USER, session_id="s1")
    svc.pause("t1", actor=TaskActor.USER, reason="pause")
    registry = SubagentRunRegistry()
    spawner, _ = _spawner()
    ctx = _ctx(
        "s1",
        {"subagent": spawner, "subagent_runs": registry, "unified_task": svc},
    )
    value = await _submit_background(ctx)
    record = registry.get(str(value["run_id"]))
    assert record is not None and record.task_id is None
    await registry.shutdown()


async def test_blocked_task_is_not_bound(tmp_path: Path) -> None:
    """阻塞中的统一任务不得绑定后台子代理。"""
    svc = _service(tmp_path)
    svc.create("t1", "任务", "完成", actor=TaskActor.USER, session_id="s1")
    svc.create(
        "child",
        "子任务",
        "子目标",
        actor=TaskActor.SYSTEM,
        source=TaskSource.SUBAGENT,
        parent_id="t1",
    )
    svc.report_child("t1", "child", "boom", ok=False)
    assert svc.get("t1").status.value == "blocked"
    registry = SubagentRunRegistry()
    spawner, _ = _spawner()
    ctx = _ctx(
        "s1",
        {"subagent": spawner, "subagent_runs": registry, "unified_task": svc},
    )
    value = await _submit_background(ctx)
    record = registry.get(str(value["run_id"]))
    assert record is not None and record.task_id is None
    await registry.shutdown()


async def test_multiple_active_tasks_not_bound_until_single_survivor(tmp_path: Path) -> None:
    """同会话存在多个活动任务（旧任务被替代但未终态）→ 无法确认归属，保守不绑定。"""
    svc = _service(tmp_path)
    svc.create("old", "旧任务", "旧目标", actor=TaskActor.USER, session_id="s1")
    svc.create("new", "新任务", "新目标", actor=TaskActor.USER, session_id="s1")
    registry = SubagentRunRegistry()
    spawner, _ = _spawner()
    ctx = _ctx(
        "s1",
        {"subagent": spawner, "subagent_runs": registry, "unified_task": svc},
    )
    first = await _submit_background(ctx)
    assert registry.get(str(first["run_id"])).task_id is None

    # 旧任务取消后唯一活动任务为 new：同会话任务切换后可可靠绑定新任务。
    svc.cancel("old", actor=TaskActor.USER, reason="superseded")
    second = await _submit_background(ctx)
    assert registry.get(str(second["run_id"])).task_id == "new"
    await registry.shutdown()


async def test_switch_after_old_paused_binds_new_active_task(tmp_path: Path) -> None:
    """旧任务暂停、新任务激活（同会话任务切换）→ 绑定当前唯一的活动任务。"""
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock)
    svc.create("old", "旧任务", "旧目标", actor=TaskActor.USER, session_id="s1")
    svc.pause("old", actor=TaskActor.USER, reason="switch")
    clock.advance(1)
    svc.create("new", "新任务", "新目标", actor=TaskActor.USER, session_id="s1")
    registry = SubagentRunRegistry()
    spawner, _ = _spawner()
    ctx = _ctx(
        "s1",
        {"subagent": spawner, "subagent_runs": registry, "unified_task": svc},
    )
    value = await _submit_background(ctx)
    assert registry.get(str(value["run_id"])).task_id == "new"
    await registry.shutdown()


async def test_background_without_unified_task_keeps_none(tmp_path: Path) -> None:
    """无统一任务服务/无活动任务：兼容原后台提交路径，task_id 保持 None。"""
    registry = SubagentRunRegistry()
    spawner, _ = _spawner()

    no_service = _ctx("s1", {"subagent": spawner, "subagent_runs": registry})
    first = await _submit_background(no_service)
    assert registry.get(str(first["run_id"])).task_id is None

    empty_service = _service(tmp_path)
    with_service = _ctx(
        "s1",
        {"subagent": spawner, "subagent_runs": registry, "unified_task": empty_service},
    )
    second = await _submit_background(with_service)
    assert registry.get(str(second["run_id"])).task_id is None
    await registry.shutdown()


async def test_broken_task_service_falls_back_without_blocking_submit(tmp_path: Path) -> None:
    """服务袋里的 unified_task 读取异常/形状不符：回退 None，不阻断后台提交。"""

    class BrokenService:
        def current_for_session(self, session_id: str) -> Any:
            raise RuntimeError("boom")

    class BrokenShape:
        def current_for_session(self, session_id: str) -> Any:
            return object()

    registry = SubagentRunRegistry()
    spawner, _ = _spawner()
    for service in (BrokenService(), BrokenShape()):
        ctx = _ctx(
            "s1",
            {"subagent": spawner, "subagent_runs": registry, "unified_task": service},
        )
        value = await _submit_background(ctx)
        assert registry.get(str(value["run_id"])).task_id is None
    await registry.shutdown()


async def test_unknown_run_blocks_resubmit_for_same_task(tmp_path: Path) -> None:
    """重启恢复的 UNKNOWN 旧运行按 task_id 阻止同任务重派。"""
    runs_path = tmp_path / "subagent_runs.jsonl"
    runs_path.write_text(
        json.dumps(
            {
                "run_id": "subrun_old",
                "parent_session": "s1",
                "task_id": "t1",
                "state": "running",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    registry = SubagentRunRegistry(path=runs_path)
    restored = registry.get("subrun_old")
    assert restored is not None and restored.state is SubagentRunState.UNKNOWN

    svc = _service(tmp_path)
    svc.create("t1", "任务", "完成", actor=TaskActor.USER, session_id="s1")
    spawner, _ = _spawner()
    ctx = _ctx(
        "s1",
        {"subagent": spawner, "subagent_runs": registry, "unified_task": svc},
    )
    with pytest.raises(RuntimeError, match="unknown outcome"):
        await TOOL.handler(
            ctx,
            TaskArgs(
                description="后台调研",
                prompt="只读调查",
                readonly=True,
                mode="background",
            ),
        )
    assert [record.run_id for record in registry.list_runs()] == ["subrun_old"]


async def test_cancel_for_task_is_scoped_and_idempotent(tmp_path: Path) -> None:
    """取消结算只命中匹配 task_id 的运行；重复结算幂等不产生重复副作用。"""
    registry = SubagentRunRegistry()

    async def body(token: CancelToken) -> tuple[str, str, str, int]:
        await token.wait()
        return ("child", "cancelled", "cancelled", 0)

    first = registry.submit(parent_session="s1", title="a", body=body, task_id="t1")
    second = registry.submit(parent_session="s1", title="b", body=body, task_id="t2")

    settled = registry.cancel_for_task("t1")
    assert settled["cancelled"] == [first.run_id]
    assert second.run_id not in settled["cancelled"]
    await registry.wait([first.run_id], timeout_s=2)

    again = registry.cancel_for_task("t1")
    assert again["cancelled"] == []
    assert again["skipped_terminal"] == [first.run_id]
    assert registry.get(second.run_id).state in (
        SubagentRunState.QUEUED,
        SubagentRunState.RUNNING,
    )

    registry.cancel_for_task("t2")
    results = await registry.wait([first.run_id, second.run_id], timeout_s=2)
    assert {record.state for record in results} == {SubagentRunState.CANCELLED}


async def test_unknown_record_settlement_preserves_error_and_is_idempotent(tmp_path: Path) -> None:
    """UNKNOWN 结算转为 CANCELLED 且保留未知原因；重复结算跳过终态。"""
    runs_path = tmp_path / "subagent_runs.jsonl"
    runs_path.write_text(
        json.dumps(
            {
                "run_id": "subrun_unknown",
                "parent_session": "s1",
                "task_id": "t1",
                "state": "running",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    registry = SubagentRunRegistry(path=runs_path)
    unknown = registry.get("subrun_unknown")
    assert unknown is not None and unknown.state is SubagentRunState.UNKNOWN
    original_error = unknown.error

    first = registry.cancel_for_task("t1", "task cancelled")
    assert first["cancelled"] == ["subrun_unknown"]
    assert first["preserved_unknown"] == ["subrun_unknown"]
    record = registry.get("subrun_unknown")
    assert record is not None
    assert record.state is SubagentRunState.CANCELLED
    assert record.error == original_error

    second = registry.cancel_for_task("t1", "task cancelled")
    assert second["cancelled"] == []
    assert second["preserved_unknown"] == []
    assert second["skipped_terminal"] == ["subrun_unknown"]


# —— F-19：运行登记处常驻内存有上限，终态运行归档可查（归档而非删除） ——


async def test_run_registry_bounds_records_and_keeps_archived_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """长序列运行后常驻表有上限；被移出的终态运行仍可按 ID/wait 查到（含 JSONL 回读）。"""
    monkeypatch.setattr("universal_agent.subagent.runs.MAX_MEMORY_RECORDS", 3)
    monkeypatch.setattr("universal_agent.subagent.runs.MAX_ARCHIVED_RECORDS", 2)
    runs_path = tmp_path / "subagent_runs.jsonl"
    registry = SubagentRunRegistry(path=runs_path)

    async def body(token: CancelToken) -> tuple[str, str, str, int]:
        return ("child", "ok", "done", 1)

    run_ids = [
        registry.submit(parent_session="s1", title=f"run-{index}", body=body).run_id
        for index in range(8)
    ]
    results = await registry.wait(run_ids, timeout_s=5)
    await asyncio.sleep(0)

    assert [record.run_id for record in results] == run_ids
    assert all(record.state is SubagentRunState.COMPLETED for record in results)
    assert len(registry._records) <= 3
    assert len(registry._archived) <= 2

    # 归档而非删除：超出常驻/内存归档上限的运行仍能按 ID 与 wait 查询到终态。
    for run_id in run_ids:
        record = registry.get(run_id)
        assert record is not None and record.state is SubagentRunState.COMPLETED
    waited = await registry.wait([run_ids[0]], timeout_s=0.1)
    assert waited and waited[0].run_id == run_ids[0]
    assert waited[0].state is SubagentRunState.COMPLETED
    # 最近完成的运行仍在列表里可见。
    assert run_ids[-1] in {record.run_id for record in registry.list_runs(parent_session="s1")}


async def test_run_registry_never_evicts_unknown_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B5：UNKNOWN 结果必须始终留在常驻表（拒绝自动重派的依据不能被上限遗忘）。"""
    monkeypatch.setattr("universal_agent.subagent.runs.MAX_MEMORY_RECORDS", 2)
    monkeypatch.setattr("universal_agent.subagent.runs.MAX_ARCHIVED_RECORDS", 2)
    runs_path = tmp_path / "subagent_runs.jsonl"
    unknown_ids = [f"subrun_unknown_{index}" for index in range(4)]
    done_ids = [f"subrun_done_{index}" for index in range(4)]
    lines = [
        json.dumps(
            {
                "run_id": run_id,
                "parent_session": "s1",
                "task_id": f"t-{index}",
                "state": "running",
            }
        )
        for index, run_id in enumerate(unknown_ids)
    ] + [
        json.dumps({"run_id": run_id, "parent_session": "s1", "state": "completed"})
        for run_id in done_ids
    ]
    runs_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    registry = SubagentRunRegistry(path=runs_path)

    assert set(registry._records) == set(unknown_ids)
    assert all(
        record.state is SubagentRunState.UNKNOWN for record in registry._records.values()
    )
    # 被移出的 completed 记录同样可查（来自 JSONL 回读），历史不丢。
    for run_id in done_ids:
        record = registry.get(run_id)
        assert record is not None and record.state is SubagentRunState.COMPLETED
    assert set(unknown_ids) <= {record.run_id for record in registry.list_runs()}
