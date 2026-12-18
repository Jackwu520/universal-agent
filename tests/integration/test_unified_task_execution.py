"""TASK-07 集中修复：验证统一任务真正接入执行链，而不只是管理方法。

全部用 FrozenClock + FakeLlm + 进程内 Runtime，无真实等待、无业务源码改动。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.goal import AcceptanceCondition, AcceptanceKind
from universal_agent.agent.kernel.types.task import (
    PlanMode,
    PlanStep,
    PlanStepStatus,
    TaskActor,
)
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.platform.infrastructure.scheduler.contracts import (
    ScheduleKind,
    ScheduleTiming,
    ScheduleType,
    TriggerStatus,
)
from universal_agent.security.policy.permission import PermissionMode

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
                    {"description": "写子任务文件", "prompt": "写 child.txt 内容为 child-content"},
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
        assert child.verification is not None and child.verification.verified is True
        assert any(child.id in item for item in parent.stage_results)
    finally:
        await rt.close()


async def test_scheduler_task_trigger_creates_one_unified_task(tmp_path: Path) -> None:
    """TASK 调度真实接入统一入口；同一触发只建一次任务，不碰 REMINDER/HEARTBEAT。"""
    rt, _llm = await _runtime(tmp_path, [])
    try:
        scheduler = rt.scheduler
        assert scheduler is not None
        first = START + timedelta(seconds=60)
        scheduler.create_schedule(
            kind=ScheduleKind.TASK,
            timing=ScheduleTiming(
                type=ScheduleType.FIXED_INTERVAL,
                first_fire_at=first,
                interval_seconds=600.0,
            ),
            payload={"unified_task": True, "objective": "定时执行统一任务"},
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
