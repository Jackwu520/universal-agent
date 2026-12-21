"""TASK-07 集中修复：验证统一任务真正接入执行链，而不只是管理方法。

全部用 FrozenClock + FakeLlm + 进程内 Runtime，无真实等待、无业务源码改动。
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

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
        svc.create("e2e", "三文件任务", "写 A、B 再汇总 C", actor=TaskActor.USER)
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
        svc.create("parallel", "并发任务", "A/B 并行，C 汇总", actor=TaskActor.USER)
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
        svc.create("conflict", "冲突任务", "同文件写入串行", actor=TaskActor.USER)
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
        svc.create("parent", "父任务", "委派子任务", actor=TaskActor.USER)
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
        svc.create("parent", "父任务", "取消清理", actor=TaskActor.USER)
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
        svc.create("restart", "重启任务", "写文件", actor=TaskActor.USER)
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
