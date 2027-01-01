"""TASK-07 集中修复：验证统一任务真正接入执行链，而不只是管理方法。

全部用 FrozenClock + FakeLlm + 进程内 Runtime，无真实等待、无业务源码改动。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import universal_agent.bootstrap.runtime_support as runtime_support
from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.goal import (
    AcceptanceCondition,
    AcceptanceKind,
)
from universal_agent.kernel.task import (
    PlanMode,
    PlanStep,
    PlanStepStatus,
    TaskActor,
    TaskRunState,
)
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.scheduler.contracts import (
    ScheduleKind,
    ScheduleTiming,
    ScheduleType,
    TriggerStatus,
)
from universal_agent.security.permission import PermissionMode
from universal_agent.task.driver import NoReadyReason
from universal_agent.task.rounds import (
    bound_task_for_session,
    execute_driven_round,
    execute_unified_task_round,
)
from universal_agent.task.service import TaskManagementError, UnifiedTaskService

START = datetime(2026, 12, 18, 16, 0, tzinfo=UTC)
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


async def _runtime(tmp_path: Path, script: list[Any]):
    registry = LlmRegistry()
    llm = FakeLlm(script)
    registry.register(llm, name="fake", make_default=SELECTION)
    rt = await Runtime.create(_settings(tmp_path), llm=registry, clock=FrozenClock(START))
    return rt, llm


def _exists(path: str) -> AcceptanceCondition:
    return AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path=path)


async def test_deterministic_three_file_execution_with_evidence(tmp_path: Path) -> None:
    """A/B 并列、C 依赖 A/B；程序用实际文件证据推进，模型只负责理解与写文件。"""
    script = [
        tool_stream(
            [
                ("c1", "write_file", {"path": "a.txt", "content": "A-content\n"}),
                ("c2", "write_file", {"path": "b.txt", "content": "B-content\n"}),
            ]
        ),
        tool_stream([("c3", "write_file", {"path": "c.txt", "content": "A-content\nB-content\n"})]),
        text_stream("三文件完成"),
    ]
    rt, llm = await _runtime(tmp_path, script)
    try:
        svc = rt.unified_tasks
        svc.create(
            "e2e",
            "三文件任务",
            "写 A、B 再汇总 C",
            actor=TaskActor.USER,
            workspace=str(tmp_path),
            operation_mode="limited_edit",
        )
        svc.set_plan(
            "e2e",
            [
                PlanStep(id="A", title="写 A", evidence=(_exists("a.txt"),), resource="a.txt"),
                PlanStep(id="B", title="写 B", evidence=(_exists("b.txt"),), resource="b.txt"),
                PlanStep(
                    id="C",
                    title="汇总 C",
                    depends_on=("A", "B"),
                    evidence=(_exists("c.txt"),),
                    resource="c.txt",
                ),
            ],
            mode=PlanMode.DAG,
        )
        log = await rt.new_session(title="e2e")
        svc.activate_for_session("e2e", str(log.session_id))
        bus = TypedEventBus()
        agent = rt.agent(log, bus=bus)
        agent.send("请执行当前任务的可执行步骤")
        result = await agent.run_turn()

        assert result is not None and result.reason == "completed"
        assert len(llm.requests) == 3
        task = svc.get("e2e")
        assert task is not None
        assert [step.status for step in task.plan.steps] == [
            PlanStepStatus.DONE,
            PlanStepStatus.DONE,
            PlanStepStatus.DONE,
        ]
        assert task.progress == 1.0
        assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "A-content\n"
        assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "B-content\n"
        assert (tmp_path / "c.txt").read_text(encoding="utf-8") == "A-content\nB-content\n"
        assert {"evidence satisfied: A", "evidence satisfied: B", "evidence satisfied: C"} <= set(
            task.stage_results
        )
    finally:
        await rt.close()


async def test_independent_steps_execute_concurrently_and_c_waits(tmp_path: Path) -> None:
    """A/B 用不同资源：两个真实工具处理器必须同时进入；C 只在 A/B 完成后可执行。"""
    script = [
        tool_stream(
            [
                ("c1", "write_file", {"path": "a.txt", "content": "A"}),
                ("c2", "write_file", {"path": "b.txt", "content": "B"}),
            ]
        ),
        tool_stream([("c3", "write_file", {"path": "c.txt", "content": "A+B"})]),
        text_stream("完成"),
    ]
    rt, llm = await _runtime(tmp_path, script)
    original = rt.tools.require("write_file")
    active = 0
    peak = 0
    started: list[str] = []
    c_seen: list[tuple[PlanStepStatus, PlanStepStatus]] = []
    barrier = asyncio.Event()
    svc = rt.unified_tasks

    async def probe(ctx: Any, args: Any) -> Any:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        started.append(str(args.path))
        if str(args.path) == "c.txt":
            task = svc.get("parallel")
            assert task is not None
            c_seen.append((task.plan.steps[0].status, task.plan.steps[1].status))
        if len(started) >= 2:
            barrier.set()
        await asyncio.wait_for(barrier.wait(), 2.0)
        active -= 1
        return await original.handler(ctx, args)

    rt.tools.register(replace(original, handler=probe), replace=True)
    try:
        svc.create(
            "parallel",
            "并发任务",
            "A/B 并行，C 汇总",
            actor=TaskActor.USER,
            workspace=str(tmp_path),
            operation_mode="limited_edit",
        )
        svc.set_plan(
            "parallel",
            [
                PlanStep(id="A", title="写 A", evidence=(_exists("a.txt"),), resource="a.txt"),
                PlanStep(id="B", title="写 B", evidence=(_exists("b.txt"),), resource="b.txt"),
                PlanStep(
                    id="C",
                    title="汇总 C",
                    depends_on=("A", "B"),
                    evidence=(_exists("c.txt"),),
                    resource="c.txt",
                ),
            ],
            mode=PlanMode.DAG,
        )
        log = await rt.new_session(title="parallel")
        svc.activate_for_session("parallel", str(log.session_id))
        agent = rt.agent(log, bus=TypedEventBus())
        agent.send("执行可执行步骤")
        first = await agent.run_turn()
        assert first is not None and first.reason == "completed"
        assert peak == 2, "独立步骤的写文件处理器必须真实重叠执行"
        assert started[:2] == ["a.txt", "b.txt"]

        # C 的处理器启动时，A/B 必须由程序依据真实证据推进为 DONE。
        assert c_seen == [(PlanStepStatus.DONE, PlanStepStatus.DONE)]
        task = svc.get("parallel")
        assert task is not None
        assert [step.status for step in task.plan.steps] == [
            PlanStepStatus.DONE,
            PlanStepStatus.DONE,
            PlanStepStatus.DONE,
        ]
        assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "A"
        assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "B"
        assert (tmp_path / "c.txt").read_text(encoding="utf-8") == "A+B"
        assert len(llm.requests) == 3
    finally:
        await rt.close()


async def test_conflicting_resource_writes_are_serialized(tmp_path: Path) -> None:
    """同一 resource 的两个步骤不得并发落盘；程序应把它们分到不同批次。"""
    script = [
        tool_stream(
            [
                ("c1", "write_file", {"path": "shared.txt", "content": "first"}),
                ("c2", "write_file", {"path": "shared.txt", "content": "second"}),
            ]
        ),
        text_stream("完成"),
    ]
    rt, _llm = await _runtime(tmp_path, script)
    original = rt.tools.require("write_file")
    active = 0
    peak = 0
    trace: list[tuple[str, str]] = []

    async def probe(ctx: Any, args: Any) -> Any:
        nonlocal active, peak
        trace.append(("start", str(args.content)))
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        trace.append(("end", str(args.content)))
        active -= 1
        return await original.handler(ctx, args)

    rt.tools.register(replace(original, handler=probe), replace=True)
    try:
        svc = rt.unified_tasks
        svc.create(
            "conflict",
            "冲突任务",
            "同文件写入串行",
            actor=TaskActor.USER,
            workspace=str(tmp_path),
            operation_mode="limited_edit",
        )
        svc.set_plan(
            "conflict",
            [
                PlanStep(
                    id="A",
                    title="写第一版",
                    evidence=(_exists("shared.txt"),),
                    resource="shared.txt",
                ),
                PlanStep(
                    id="B",
                    title="写第二版",
                    evidence=(_exists("shared.txt"),),
                    resource="shared.txt",
                ),
            ],
            mode=PlanMode.DAG,
        )
        assert len(svc.parallel_ready_steps("conflict")) == 2
        log = await rt.new_session(title="conflict")
        svc.activate_for_session("conflict", str(log.session_id))
        agent = rt.agent(log, bus=TypedEventBus())
        agent.send("执行可执行步骤")
        result = await agent.run_turn()
        assert result is not None and result.reason == "completed"
        assert peak == 1, "同一资源的写入不得并发"
        assert trace == [
            ("start", "first"),
            ("end", "first"),
            ("start", "second"),
            ("end", "second"),
        ]
        assert (tmp_path / "shared.txt").read_text(encoding="utf-8") == "second"
    finally:
        await rt.close()


async def test_pause_cancel_and_revoke_reach_real_control(tmp_path: Path) -> None:
    rt, _llm = await _runtime(tmp_path, [])
    try:
        svc = rt.unified_tasks
        cancelled: list[str] = []
        svc.create(
            "control",
            "控制任务",
            "观察控制面",
            session_id="s-control",
            authorization_ref="auth:1",
            actor=TaskActor.USER,
        )
        svc.register_control("s-control", lambda _sid, reason: cancelled.append(reason))
        assert svc.tool_execution_block_reason("s-control") is None
        svc.pause("control")
        assert "paused" in (svc.tool_execution_block_reason("s-control") or "")
        svc.resume("control")
        svc.revoke_authorization("auth:1")
        assert "revoked" in (svc.tool_execution_block_reason("s-control") or "")
        svc.cancel("control", reason="user stopped")
        assert cancelled == ["user stopped"]
    finally:
        await rt.close()


async def test_subagent_delegation_links_parent_and_reports_result(tmp_path: Path) -> None:
    script = [
        tool_stream(
            [
                (
                    "c1",
                    "task",
                    {
                        "description": "写子任务文件",
                        "prompt": "写 child.txt 内容为 child-content",
                        "step_id": "write",
                    },
                )
            ]
        ),
        tool_stream([("c2", "write_file", {"path": "child.txt", "content": "child-content"})]),
        text_stream("子任务完成"),
        text_stream("父任务完成"),
    ]
    rt, _llm = await _runtime(tmp_path, script)
    try:
        svc = rt.unified_tasks
        svc.create(
            "parent",
            "父任务",
            "委派子任务",
            actor=TaskActor.USER,
            workspace=str(tmp_path),
            operation_mode="limited_edit",
        )
        svc.set_plan(
            "parent",
            [PlanStep(id="write", title="写子任务文件")],
            mode=PlanMode.LIGHTWEIGHT,
        )
        log = await rt.new_session(title="parent")
        svc.activate_for_session("parent", str(log.session_id))
        agent = rt.agent(log, bus=TypedEventBus())
        agent.send("把子任务交给子代理")
        result = await agent.run_turn()

        assert result is not None and result.reason == "completed"
        parent = svc.get("parent")
        assert parent is not None and len(parent.links.child_ids) == 1
        child = svc.get(parent.links.child_ids[0])
        assert child is not None
        assert child.links.parent_id == "parent"
        assert child.links.primary_session_id != str(log.session_id)
        # 子代理 turn 正常结束只是"自报完成"，不能直接成为系统已验证事实（S-03）。
        # verified 必须由父任务核验器/用户给出；这里只应留下声明态。
        assert child.verification is not None and child.verification.verified is False
        assert "declared by subagent" in child.verification.reason
        assert any(child.id in item for item in parent.stage_results)
        # step_id 把子代理完成写回触发它的 DAG 节点：成功也只是声明态，不冒充核验通过。
        write_step = next(s for s in parent.plan.steps if s.id == "write")
        assert write_step.status is PlanStepStatus.RUNNING
        assert "子任务完成" in (write_step.declared_result or "")
        assert write_step.session_id == child.links.primary_session_id
    finally:
        await rt.close()


async def test_subagent_cancel_cleans_bound_dag_step(tmp_path: Path, monkeypatch: Any) -> None:
    """审阅补充：子代理被取消时不能把 DAG 节点永久留在 RUNNING。"""
    script = [
        tool_stream(
            [
                (
                    "c1",
                    "task",
                    {
                        "description": "取消中的子任务",
                        "prompt": "读文件后返回",
                        "step_id": "write",
                    },
                )
            ]
        )
    ]

    cancelled_calls = 0

    async def _cancelled(_agent: object) -> None:
        nonlocal cancelled_calls
        cancelled_calls += 1
        raise asyncio.CancelledError("forced cancel")

    # _run_child 的真实消费位置在 bootstrap.runtime_support（子代理 spawn 分支），
    # 必须替换该模块的全局函数，取消才会真正进入子 Agent 执行 → 取消 → 节点结算链路。
    monkeypatch.setattr(runtime_support, "_run_child", _cancelled)
    rt, _llm = await _runtime(tmp_path, script)
    try:
        svc = rt.unified_tasks
        svc.create(
            "parent",
            "父任务",
            "取消清理",
            actor=TaskActor.USER,
            workspace=str(tmp_path),
            operation_mode="limited_edit",
        )
        svc.set_plan(
            "parent",
            [PlanStep(id="write", title="取消中的步骤")],
            mode=PlanMode.LIGHTWEIGHT,
        )
        log = await rt.new_session(title="parent")
        svc.activate_for_session("parent", str(log.session_id))
        agent = rt.agent(log, bus=TypedEventBus())
        agent.send("委派子代理")
        with contextlib.suppress(asyncio.CancelledError):
            await agent.run_turn()

        parent = svc.get("parent")
        assert parent is not None and len(parent.links.child_ids) == 1
        step = next(s for s in parent.plan.steps if s.id == "write")
        assert step.status is PlanStepStatus.FAILED
        assert "CancelledError" in (step.failure or "")
        assert any("forced cancel" in item for item in parent.stage_results)
        child = svc.get(parent.links.child_ids[0])
        assert child is not None
        assert child.verification is not None and child.verification.verified is False
        assert "aborted" in child.verification.reason
        # 探针：模拟取消必须真实进入生产子 Agent 执行分支（而不是只改对 monkeypatch 路径）。
        assert cancelled_calls >= 1
    finally:
        await rt.close()


async def test_scheduler_task_trigger_creates_one_unified_task(tmp_path: Path) -> None:
    """TASK 调度真实接入统一入口；同一触发只建一次任务，不碰 REMINDER/HEARTBEAT。"""
    rt, _llm = await _runtime(tmp_path, [])
    try:
        scheduler = rt.scheduler
        assert scheduler is not None
        # 触发建任务走 Proactive 决策门：EXECUTE 决策需要显式登记的授权引用，
        # payload 缺 intent/authorization_ref 时只会留下 BLOCKED 认领，不建任务。
        assert rt.proactive is not None
        rt.proactive.authorizer.grant("auth:scheduler-unified-task")
        first = START + timedelta(seconds=60)
        scheduler.create_schedule(
            kind=ScheduleKind.TASK,
            timing=ScheduleTiming(
                type=ScheduleType.FIXED_INTERVAL,
                first_fire_at=first,
                interval_seconds=600.0,
            ),
            payload={
                "unified_task": True,
                "objective": "定时执行统一任务",
                "intent": "execute",
                "authorization_ref": "auth:scheduler-unified-task",
            },
        )
        if isinstance(rt.clock, FrozenClock):
            rt.clock.advance(60)
        assert await scheduler.tick() == 1
        assert await scheduler.tick() == 0
        tasks = [task for task in rt.unified_tasks.list_tasks() if task.source.value == "schedule"]
        assert len(tasks) == 1
        assert tasks[0].brief.objective == "定时执行统一任务"
        triggers = scheduler.list_triggers()
        assert all(trigger.status is TriggerStatus.PROCESSED for trigger in triggers)
    finally:
        await rt.close()


async def test_restart_keeps_session_plan_and_artifacts(tmp_path: Path) -> None:
    script = [
        tool_stream([("c1", "write_file", {"path": "a.txt", "content": "A"})]),
        text_stream("done"),
    ]
    rt, _llm = await _runtime(tmp_path, script)
    try:
        svc = rt.unified_tasks
        svc.create(
            "restart",
            "重启任务",
            "写文件",
            actor=TaskActor.USER,
            workspace=str(tmp_path),
            operation_mode="limited_edit",
        )
        svc.set_plan(
            "restart",
            [PlanStep(id="A", title="写 A", evidence=(_exists("a.txt"),))],
            mode=PlanMode.DIRECT,
        )
        log = await rt.new_session(title="restart")
        session_id = str(log.session_id)
        svc.activate_for_session("restart", session_id)
        agent = rt.agent(log, bus=TypedEventBus())
        agent.send("写 a.txt")
        await agent.run_turn()
    finally:
        await rt.close()

    rt2, _llm2 = await _runtime(tmp_path, [])
    try:
        task = rt2.unified_tasks.get("restart")
        assert task is not None
        assert task.links.primary_session_id == session_id
        assert task.plan.steps[0].status is PlanStepStatus.DONE
        assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "A"
    finally:
        await rt2.close()


@pytest.mark.parametrize(
    ("phase", "reason", "expected"),
    [
        ("failed", NoReadyReason.DEP_FAILED, TaskRunState.BLOCKED),
        ("running", NoReadyReason.WAIT_CHILD, TaskRunState.WAIT_CHILD),
        ("approval", NoReadyReason.WAIT_APPROVAL, TaskRunState.WAIT_APPROVAL),
    ],
)
async def test_no_ready_reason_keeps_run_state_in_existing_enum_after_restart(
    tmp_path: Path, phase: str, reason: NoReadyReason, expected: TaskRunState
) -> None:
    rt, llm = await _runtime(tmp_path, [])
    try:
        svc = rt.unified_tasks
        svc.create("no-ready", "等待中的任务", "不应重复派发", workspace=str(tmp_path))
        svc.set_plan("no-ready", [PlanStep(id="one", title="单一步骤")])
        log = await rt.new_session(title="no-ready")
        session_id = str(log.session_id)
        svc.activate_for_session("no-ready", session_id)
        if phase == "failed":
            svc.fail_step("no-ready", "one", "explicit test failure")
        elif phase == "running":
            svc.start_step("no-ready", "one", session_id=session_id)
        else:
            assert svc.mark_step_awaiting_approval("no-ready", "approval-one") == "one"
        agent = rt.agent(log, bus=TypedEventBus())
        report = await execute_unified_task_round(
            runtime=rt, log=log, agent=agent, task=svc.get("no-ready"), session_id=session_id
        )
        task = svc.get("no-ready")
        assert not report.ran
        assert report.no_ready_reason is reason
        assert reason.value in report.detail
        assert task.run_state in {state.value for state in TaskRunState}
        assert task.run_state == expected.value
        assert not llm.requests
        assert agent.inbox.pending() == 0
    finally:
        await rt.close()
    rebuilt, rebuilt_llm = await _runtime(tmp_path, [])
    try:
        restored = rebuilt.unified_tasks.get("no-ready")
        assert restored is not None
        assert restored.run_state == expected.value
        assert restored.links.primary_session_id == session_id
        assert not rebuilt_llm.requests
    finally:
        await rebuilt.close()


async def test_bound_project_mismatch_pauses_before_evidence_or_first_dispatch(
    tmp_path: Path,
) -> None:
    rt, llm = await _runtime(tmp_path, [])
    try:
        svc = rt.unified_tasks
        log = await rt.new_session(title="项目绑定")
        sid = str(log.session_id)
        original = tmp_path / "other"
        original.mkdir()
        (tmp_path / "report.md").write_text("错误项目", encoding="utf-8")
        svc.create("old", "之前的任务", "old", session_id=sid)
        svc.cancel("old")
        task = svc.create("pinned", "项目任务", "不可换根", session_id=sid, workspace=str(original))
        svc.set_plan("pinned", [PlanStep(id="a", title="验证", evidence=(_exists("report.md"),))])
        svc.set_notify_state("old", "sent")
        assert bound_task_for_session(svc, sid) is task
        agent = rt.agent(log, bus=TypedEventBus())
        report = await execute_unified_task_round(
            runtime=rt, log=log, agent=agent, task=task, session_id=sid
        )
        assert not report.ran and "执行根" in report.detail
        assert (
            task.status.value == "paused" and task.plan.steps[0].status is not PlanStepStatus.DONE
        )
        assert not llm.requests and not agent.inbox.pending() and not svc.has_any_dispatch("pinned")
    finally:
        await rt.close()


async def test_driver_rechecks_waiting_task_and_never_reactivates_older_on_cancel(
    tmp_path: Path,
) -> None:
    rt, llm = await _runtime(tmp_path, [])
    try:
        svc = rt.unified_tasks
        log = await rt.new_session(title="多任务")
        sid = str(log.session_id)
        bus = TypedEventBus()
        agent = rt.agent(log, bus=bus)
        first = svc.create("first", "等待审批", "先创建", session_id=sid, workspace=str(tmp_path))
        svc.set_run_state(first.id, "wait_approval")
        for phase in ("waiting", "cancelled"):
            if phase == "cancelled":
                second = svc.create(
                    "second", "第二项", "后创建", session_id=sid, workspace=str(tmp_path)
                )
                svc.cancel(second.id)
                svc.set_notify_state(second.id, "sent")
                assert bound_task_for_session(svc, sid) is second
            result = await execute_driven_round(
                runtime=rt, log=log, agent=agent, bus=bus, session_id=sid
            )
            assert not result.ran and not llm.requests and agent.inbox.pending() == 0
            assert first.run_state == "wait_approval" and not svc.has_any_dispatch(first.id)
    finally:
        await rt.close()


@pytest.mark.parametrize("limit", [1, 256])
async def test_later_cancel_stops_ready_task_at_same_clock_even_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    monkeypatch.setattr("universal_agent.task.service.MAX_RESIDENT_TASKS", limit)
    monkeypatch.setattr("universal_agent.task.service.MAX_ARCHIVED_TASKS", 0)
    for first_run in (True, False):
        rt, llm = await _runtime(tmp_path, [])
        try:
            svc = rt.unified_tasks
            if first_run:
                log = await rt.new_session(title="相同时间戳")
                sid = str(log.session_id)
                first = svc.create(
                    "first", "可执行", "先登记", session_id=sid, workspace=str(tmp_path)
                )
                svc.set_plan(first.id, [PlanStep(id="ready", title="待执行")])
                second = svc.create(
                    "second", "已取消", "后登记", session_id=sid, workspace=str(tmp_path)
                )
                assert svc.current_for_session(sid) is second
                svc.cancel(second.id)
                assert first.updated_at == second.updated_at and first.revision == second.revision
            else:
                log = await rt.open_session(sid)
            assert [step.id for step in svc.ready_steps("first")] == ["ready"]
            bound = bound_task_for_session(svc, sid)
            assert bound is not None and bound.id == "second" and bound.status.value == "cancelled"
            bus = TypedEventBus()
            agent = rt.agent(log, bus=bus)
            report = await execute_driven_round(
                runtime=rt, log=log, agent=agent, bus=bus, session_id=sid
            )
            assert not report.ran and not llm.requests and agent.inbox.pending() == 0
            if not first_run:
                third = svc.create("third", "新任务", "明确的新登记", session_id=sid)
                svc.set_notify_state("second", "sent")
                assert bound_task_for_session(svc, sid) is third
        finally:
            await rt.close()


@pytest.mark.parametrize("limit", [1, 256])
def test_explicit_resume_reclaims_dispatch_priority_and_rolls_back_failed_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    monkeypatch.setattr("universal_agent.task.service.MAX_RESIDENT_TASKS", limit)
    monkeypatch.setattr("universal_agent.task.service.MAX_ARCHIVED_TASKS", 0)
    path = tmp_path / "tasks.json"
    clock = FrozenClock(START)
    svc = UnifiedTaskService(path, clock=clock)
    first = svc.create("first", "原任务", "执行", session_id="s")
    svc.set_plan(first.id, [PlanStep(id="ready", title="待执行")])
    child = svc.create("child", "子任务", "执行", parent_id=first.id, session_id="child-session")
    svc.pause(first.id)
    second = svc.create("second", "新任务", "执行", session_id="s")
    svc.cancel(second.id)
    assert bound_task_for_session(svc, "s") is second
    before = (first.model_dump(), child.model_dump())

    def reject(*args: object, durable: bool) -> None:
        assert durable
        raise OSError("resume failed")

    with monkeypatch.context() as mp:
        mp.setattr("universal_agent.task.service.atomic_write_text", reject)
        with pytest.raises(OSError, match="resume failed"):
            svc.resume(first.id)
    assert (first.model_dump(), child.model_dump()) == before
    assert bound_task_for_session(svc, "s") is second
    restored = UnifiedTaskService(path, clock=clock)
    assert bound_task_for_session(restored, "s").id == second.id
    assert restored.resume(first.id).status.value == "active"
    assert restored.get(child.id).status.value == "active"
    assert bound_task_for_session(restored, "s").id == first.id
    clock.advance(60)
    rebuilt = UnifiedTaskService(path, clock=clock)
    rebuilt.set_notify_state(second.id, "sent")
    for service in (rebuilt, UnifiedTaskService(path, clock=clock)):
        assert bound_task_for_session(service, "s").id == first.id
        assert [step.id for step in service.ready_steps(first.id)] == ["ready"]


def test_cold_terminal_binding_does_not_turn_into_legacy_goal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("universal_agent.task.service.MAX_RESIDENT_TASKS", 1)
    monkeypatch.setattr("universal_agent.task.service.MAX_ARCHIVED_TASKS", 0)
    path = tmp_path / "tasks.json"
    service = UnifiedTaskService(path)
    service.create("original", "会话任务", "任务", session_id="session")
    service.cancel("original")
    service.create("new", "另一个会话", "任务", session_id="other")
    for svc in (service, UnifiedTaskService(path)):
        assert [row.id for row in svc.list_tasks()] == ["new"]
        terminal = bound_task_for_session(svc, "session")
        assert (
            terminal is not None
            and terminal.id == "original"
            and terminal.status.value == "cancelled"
        )
        assert bound_task_for_session(svc, "unknown") is None
        assert not svc.archive_blocks_dispatch("unknown")
        assert svc.archive_blocks_dispatch("session")
    with path.with_name("tasks.json.archive.jsonl").open("ab") as damaged:
        damaged.write(b"\xff\n")
    recovered = UnifiedTaskService(path)
    assert bound_task_for_session(recovered, "session").id == "original"
    assert recovered.archive_blocks_dispatch("session")
    assert recovered.archive_blocks_dispatch("unknown")
    assert not recovered.archive_blocks_dispatch("other")
    assert bound_task_for_session(recovered, "other").id == "new"
    missing = tmp_path / "missing.json"
    missing.with_name("missing.json.archive.jsonl").write_bytes(
        path.with_name("tasks.json.archive.jsonl").read_bytes().split(b"\n", 1)[0] + b"\n"
    )
    orphan = UnifiedTaskService(missing)
    assert bound_task_for_session(orphan, "session").id == "original"
    assert orphan.archive_blocks_dispatch("other")
    with pytest.raises(OSError, match="primary task store missing"):
        orphan.create("new", "未知", "不能重建空库")
    assert not missing.exists()


def test_creation_rollback_at_archive_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "tasks.json"
    monkeypatch.setattr("universal_agent.task.service.MAX_RESIDENT_TASKS", 1)
    monkeypatch.setattr("universal_agent.task.service.MAX_ARCHIVED_TASKS", 0)
    svc = UnifiedTaskService(path)
    old = svc.create('a"b', "旧任务", "旧")
    svc.cancel(old.id)

    def reject(*args: object, durable: bool) -> None:
        assert durable
        raise OSError("primary store failed")

    with monkeypatch.context() as mp:
        mp.setattr("universal_agent.task.service.atomic_write_text", reject)
        with pytest.raises(OSError):
            svc.create("failed", "失败", "未保存")
        assert svc.list_tasks() == [old] and svc.get("failed") is None
    assert UnifiedTaskService(path).list_tasks() == [old]
    svc.create("next", "新任务", "新")
    rebuilt = UnifiedTaskService(path)
    assert rebuilt.get(old.id) == old and rebuilt.get("failed") is None
    with pytest.raises(TaskManagementError, match="already exists"):
        rebuilt.create(old.id, "重复", "重复")
    with path.with_name("tasks.json.archive.jsonl").open("a", encoding="utf-8") as archive:
        archive.write('{"damaged":\n')
    with pytest.raises(OSError, match="archive"):
        rebuilt.create("unknown", "归档异常", "不能假定编号可用")
    assert rebuilt.get("unknown") is None
    with path.with_name("tasks.json.archive.jsonl").open("ab") as damaged:
        damaged.write(b"\xff\n")
    reloaded = UnifiedTaskService(path)
    assert reloaded.get("next") is not None
    assert reloaded.get(old.id) == old
    with pytest.raises(OSError, match="archive"):
        reloaded.create("another", "损坏编码", "不能假定编号可用")


@pytest.mark.parametrize("kind", ["first", "replan", "dag"])
async def test_unified_round_reserves_once_before_delivery_and_stops_at_limit(
    tmp_path: Path, kind: str
) -> None:
    rt, llm = await _runtime(tmp_path, [text_stream("需补充说明")])
    try:
        svc = rt.unified_tasks
        log = await rt.new_session(title="轮数")
        sid = str(log.session_id)
        task = svc.create(
            "bounded", "限额", "按预算推进", workspace=str(tmp_path), session_id=sid, round_limit=1
        )
        if kind != "first":
            svc.set_plan(
                task.id, [PlanStep(id=key, title=key) for key in ("a", "b")], mode=PlanMode.DAG
            )
        if kind == "replan":
            svc.amend_brief(task.id, objective="新要求", actor=TaskActor.USER)
        svc.set_autonomy(task.id, enabled=True, max_rounds=100)
        agent = rt.agent(log, bus=TypedEventBus())
        original_send = agent.send

        def check_saved(*args: Any, **kwargs: Any) -> Any:
            saved = json.loads(svc.path.read_text(encoding="utf-8"))["tasks"][0]
            assert saved["round_budget"] == {"limit": 1, "used": 1}
            assert saved["dispatch_pending"] and saved["run_state"] == "running"
            assert (
                saved["history"][-1]["action"]
                == {
                    "first": "dispatch_first_execution",
                    "replan": "dispatch_replan_v2",
                    "dag": "dispatch_steps",
                }[kind]
            )
            return original_send(*args, **kwargs)

        with patch.object(agent, "send", side_effect=check_saved) as send:
            report = await execute_unified_task_round(
                runtime=rt, log=log, task=task, agent=agent, session_id=sid
            )
            assert report.ran and len(llm.requests) == 1
            assert task.status.value == "paused" and not task.dispatch_pending
            assert task.round_budget.used == task.round_budget.limit == 1
            with pytest.raises(TaskManagementError, match="轮数"):
                svc.resume(task.id)
            svc.replan(task.id, [PlanStep(id="next", title="新计划")])
            svc.fail_step(task.id, "next", "迟到失败")
            assert task.status.value == "paused"
            again = await execute_unified_task_round(
                runtime=rt, log=log, task=task, agent=agent, session_id=sid
            )
            assert not again.ran and not agent.inbox.pending()
            send.assert_called_once()
    finally:
        await rt.close()
    rt, llm = await _runtime(tmp_path, [])
    try:
        restored = rt.unified_tasks.get("bounded")
        assert restored.status.value == "paused" and not restored.dispatch_pending
        assert restored.round_budget.used == restored.round_budget.limit == 1
        assert restored.autonomy.max_rounds == 100 and not llm.requests
    finally:
        await rt.close()


@pytest.mark.parametrize("fault", ["save", "send", "turn"])
async def test_round_fault_does_not_refund_possible_delivery_or_persist_failed_precharge(
    tmp_path: Path, fault: str
) -> None:
    rt, llm = await _runtime(tmp_path, [])
    try:
        svc = rt.unified_tasks
        log = await rt.new_session(title="落盘")
        sid = str(log.session_id)
        task = svc.create(
            "fault", "检查", "保存", workspace=str(tmp_path), session_id=sid, round_limit=2
        )
        agent = rt.agent(log, bus=TypedEventBus())
        before = task.model_dump()
        target, name = {
            "save": (svc, "_save"),
            "send": (agent, "send"),
            "turn": (agent, "run_turn"),
        }[fault]
        with (
            patch.object(target, name, side_effect=OSError(fault)),
            pytest.raises(OSError, match=fault),
        ):
            await execute_unified_task_round(
                runtime=rt, log=log, task=task, agent=agent, session_id=sid
            )
        assert not llm.requests
        if fault == "save":
            assert not agent.inbox.pending() and not svc.has_any_dispatch(task.id)
            assert task.model_dump() == before
        else:
            assert task.status.value == "paused" and not task.dispatch_pending
        svc.create("other", "无关", "后续保存")
        stored = UnifiedTaskService(svc.path).get(task.id)
        assert stored.round_budget.used == (0 if fault == "save" else 1)
        assert stored == task
    finally:
        await rt.close()


async def test_final_budgeted_round_still_runs_real_verification(tmp_path: Path) -> None:
    rt, _ = await _runtime(tmp_path, [text_stream("完成")])
    try:
        svc = rt.unified_tasks
        log = await rt.new_session(title="终验")
        sid = str(log.session_id)
        condition = _exists("done.md")
        task = svc.create(
            "finish",
            "最后一轮",
            "核实",
            session_id=sid,
            workspace=str(tmp_path),
            round_limit=1,
            acceptance=[condition],
        )
        svc.set_plan(task.id, [PlanStep(id="a", title="文件", evidence=(condition,))])
        agent = rt.agent(log, bus=TypedEventBus())
        original = agent.run_turn

        async def deliver() -> Any:
            result = await original()
            (tmp_path / "done.md").write_text("核对", encoding="utf-8")
            return result

        with patch.object(agent, "run_turn", side_effect=deliver):
            report = await execute_unified_task_round(
                runtime=rt, log=log, task=task, agent=agent, session_id=sid
            )
        assert report.ran and report.verification and report.verification.verified
        assert (
            task.status.value == "completed"
            and task.round_budget.used == 1
            and not task.dispatch_pending
        )
        assert UnifiedTaskService(svc.path).get(task.id).status.value == "completed"
    finally:
        await rt.close()


@pytest.mark.parametrize("limit", [1, 3])
def test_unfinished_dispatch_checkpoint_restarts_paused_even_without_running_steps(
    tmp_path: Path, limit: int
) -> None:
    path = tmp_path / "tasks.json"
    svc = UnifiedTaskService(path)
    task = svc.create("interrupted", "任务", "未收尾", round_limit=limit, session_id="s")
    svc.set_plan(task.id, [PlanStep(id="a", title="一"), PlanStep(id="b", title="二")])
    assert svc.record_dispatch(
        task.id, "dispatch_steps", session_id="s", expected_revision=task.revision, event_seq=0
    )
    svc.set_run_state(task.id, "idle")
    assert not svc.record_dispatch(
        task.id, "dispatch_steps", session_id="s", expected_revision=task.revision, event_seq=1
    )
    for _ in range(2):
        svc = UnifiedTaskService(path)
        restored = svc.get(task.id)
        assert restored.status.value == "paused" and restored.round_budget.used == 1
        assert not restored.dispatch_pending and all(
            step.status.value == "pending" for step in restored.plan.steps
        )
        assert sum(row.action == "dispatch_interrupted" for row in restored.history) == 1
        assert svc.dispatch_watermark(task.id, "dispatch_steps") == 0


def test_legacy_budget_initialization_and_corrupt_budget_is_not_reset(tmp_path: Path) -> None:
    path = tmp_path / "tasks.json"
    svc = UnifiedTaskService(path)
    svc.create("old", "历史", "无预算")
    raw = json.loads(path.read_text(encoding="utf-8"))
    del raw["tasks"][0]["round_budget"]
    del raw["tasks"][0]["dispatch_pending"]
    path.write_text(json.dumps(raw), encoding="utf-8")
    restored = UnifiedTaskService(path).get("old")
    assert restored.round_budget.model_dump() == {"limit": 20, "used": 0}
    for bad in (None, {"limit": 4}, {"limit": 1, "used": 2}, {"limit": 3, "used": False}):
        raw["tasks"][0]["round_budget"] = bad
        path.write_text(json.dumps(raw), encoding="utf-8")
        with pytest.raises(TaskManagementError, match="cannot load"):
            UnifiedTaskService(path)


def test_verification_commit_failure_preserves_checkpoint_through_save_and_restart(
    tmp_path: Path,
) -> None:
    svc = UnifiedTaskService(tmp_path / "tasks.json")
    task = svc.create(
        "commit",
        "终验",
        "实际产物",
        session_id="s",
        workspace=str(tmp_path),
        acceptance=[_exists("done.md")],
        round_limit=2,
    )
    assert svc.record_dispatch(
        task.id, "dispatch_steps", session_id="s", expected_revision=task.revision, event_seq=0
    )
    (tmp_path / "done.md").write_text("完成", encoding="utf-8")
    verified = svc.evaluate_task_verification(task.id, workspace=tmp_path)
    assert verified.verified
    before = task.model_dump()
    terminals = []
    svc.register_terminal_callback(lambda *args: terminals.append(args))
    with patch.object(svc, "_save", side_effect=OSError("terminal save failed")):
        with pytest.raises(OSError, match="terminal save failed"):
            svc.complete(task.id, verified)
    assert svc.get(task.id) is task and task.model_dump() == before
    assert task.dispatch_pending and task.round_budget.used == 1 and not terminals
    svc.create("unrelated", "无关", "不能夹带虚假终态")
    saved = next(
        t for t in json.loads(svc.path.read_text(encoding="utf-8"))["tasks"] if t["id"] == task.id
    )
    assert saved["status"] == "active" and saved["dispatch_pending"]
    assert saved["verification"] is None and not saved["settlement_pending"]
    restored = UnifiedTaskService(svc.path).get(task.id)
    assert restored.status.value == "paused" and restored.round_budget.used == 1
    assert not restored.dispatch_pending and restored.verification is None
    assert not any(item.action == "complete" for item in restored.history)
    assert not terminals


async def test_final_verification_save_outage_never_leaks_completed_state(tmp_path: Path) -> None:
    rt, _ = await _runtime(tmp_path, [text_stream("完成")])
    try:
        svc = rt.unified_tasks
        log = await rt.new_session(title="终验故障")
        sid = str(log.session_id)
        condition = _exists("done.md")
        task = svc.create(
            "outage",
            "终验",
            "保存必须确认",
            session_id=sid,
            workspace=str(tmp_path),
            acceptance=[condition],
            round_limit=1,
        )
        svc.set_plan(task.id, [PlanStep(id="a", title="产物", evidence=(condition,))])
        agent = rt.agent(log, bus=TypedEventBus())
        run, save = agent.run_turn, svc._save
        failed = False

        async def deliver() -> Any:
            result = await run()
            (tmp_path / "done.md").write_text("完成", encoding="utf-8")
            return result

        def fail_terminal_and_later() -> None:
            nonlocal failed
            failed = failed or task.status.value == "completed"
            if failed:
                raise OSError("terminal storage outage")
            save()

        with (
            patch.object(agent, "run_turn", side_effect=deliver),
            patch.object(svc, "_save", side_effect=fail_terminal_and_later),
        ):
            with pytest.raises(OSError, match="terminal storage outage"):
                await execute_unified_task_round(
                    runtime=rt, log=log, task=task, agent=agent, session_id=sid
                )
        assert failed and task.status.value != "completed" and task.dispatch_pending
        assert task.round_budget.used == 1 and not task.settlement_pending
        assert task.verification is None
        svc.create("unrelated", "无关", "保持未知")
        restored = UnifiedTaskService(svc.path).get(task.id)
        assert restored.status.value == "paused" and restored.round_budget.used == 1
        assert not restored.dispatch_pending and restored.verification is None
        assert not any(item.action == "complete" for item in restored.history)
    finally:
        await rt.close()
