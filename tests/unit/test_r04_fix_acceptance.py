"""UA-R04~R06 / FIX-01~02 最小定向验收：只覆盖本次改动的关键行为契约。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from universal_agent.agent.loop import AgentStatus
from universal_agent.context.task_state import render_task_state, todos_mirror_plan
from universal_agent.kernel.clock import FrozenClock, SystemClock
from universal_agent.kernel.goal import AcceptanceCondition, AcceptanceKind
from universal_agent.kernel.ids import new_session_id
from universal_agent.kernel.task import (
    ExecutionPlan,
    PlanMode,
    PlanStep,
    TaskBrief,
    TaskVerification,
    UnifiedTask,
    UnifiedTaskStatus,
)
from universal_agent.kernel.todo import TodoItem, TodoStatus
from universal_agent.session.events import TurnEndReason
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore
from universal_agent.task.memory.render import SourceRef, TaskRecord, TaskSnapshot
from universal_agent.task.rounds import (
    _ready_dispatch_message,
    execute_unified_task_round,
    reconcile_terminal_settlements,
)
from universal_agent.task.service import UnifiedTaskService

START = datetime(2026, 12, 22, 9, 0, tzinfo=UTC)


def _svc(path: Path) -> UnifiedTaskService:
    return UnifiedTaskService(path, clock=FrozenClock(START))


def test_fix01_settlement_marker_independent_of_notify_and_reconciles_safely(
    tmp_path: Path,
) -> None:
    (tmp_path / "ok").mkdir()
    (tmp_path / "fail").mkdir()
    svc = _svc(tmp_path / "ok" / "tasks.json")
    svc.create("t1", "t1", "完成目标")
    svc.set_notify_state("t1", "read", reason="already read")
    done = svc.complete("t1", TaskVerification(verified=True, reason="file exists"))
    # 通知已读不影响待结算登记，且与状态同次落盘。
    assert done.status is UnifiedTaskStatus.COMPLETED
    assert done.notify_state == "read"
    assert done.settlement_pending is True
    assert _svc(tmp_path / "ok" / "tasks.json").get("t1").settlement_pending is True

    ok_runtime = SimpleNamespace(
        unified_tasks=svc, approvals=None, notifications=None, subagent_runs=None
    )
    stats = asyncio.run(reconcile_terminal_settlements(ok_runtime))
    assert stats["reconciled"] == 1
    assert svc.get("t1").settlement_pending is False
    assert _svc(tmp_path / "ok" / "tasks.json").get("t1").settlement_pending is False

    # 结算失败必须保留标记，下次启动重试，不得错清。
    fail_svc = _svc(tmp_path / "fail" / "tasks.json")
    fail_svc.create("t2", "t2", "完成目标")
    fail_svc.set_notify_state("t2", "read", reason="already read")
    fail_svc.complete("t2", TaskVerification(verified=True, reason="file exists"))

    class _FailingApprovals:
        async def cancel_for_task_settlement(self, *args: object, **kwargs: object):
            raise RuntimeError("settlement unavailable")

    fail_runtime = SimpleNamespace(
        unified_tasks=fail_svc,
        approvals=_FailingApprovals(),
        notifications=None,
        subagent_runs=None,
    )
    stats2 = asyncio.run(reconcile_terminal_settlements(fail_runtime))
    assert stats2["skipped"] == 1
    assert fail_svc.get("t2").settlement_pending is True
    assert _svc(tmp_path / "fail" / "tasks.json").get("t2").settlement_pending is True

    # FIX-02：底层整体 ok=True 但子代理带错误，也算部分失败，不得清除标记。
    (tmp_path / "partial").mkdir()
    partial_svc = _svc(tmp_path / "partial" / "tasks.json")
    partial_svc.create("t3", "t3", "完成目标")
    partial_svc.set_notify_state("t3", "read", reason="already read")
    partial_svc.complete("t3", TaskVerification(verified=True, reason="file exists"))

    class _PartialApprovals:
        async def cancel_for_task_settlement(self, *args: object, **kwargs: object):
            return {
                "ok": True,
                "approvals_cancelled": ["apr_1"],
                "subagents": {"error": "RuntimeError: child cancel failed"},
            }

    partial_runtime = SimpleNamespace(
        unified_tasks=partial_svc,
        approvals=_PartialApprovals(),
        notifications=None,
        subagent_runs=None,
    )
    stats3 = asyncio.run(reconcile_terminal_settlements(partial_runtime))
    assert stats3["skipped"] == 1
    assert partial_svc.get("t3").settlement_pending is True


def test_fix02_user_cancelled_round_does_not_pause_formal_task(tmp_path: Path) -> None:
    svc = UnifiedTaskService(tmp_path / "tasks.json", clock=SystemClock())
    svc.create("t1", "t1", "任务目标不应出现在派发消息中", workspace=str(tmp_path))
    svc.set_plan(
        "t1",
        [PlanStep(id="A", title="汇总退款")],
        mode=PlanMode.DAG,
    )

    class _Inbox:
        def pending(self, *_args: object) -> int:
            return 0

    class _CancelAgent:
        def __init__(self) -> None:
            self.status = AgentStatus.IDLE
            self.inbox = _Inbox()
            self.sent: list[str] = []

        def send(self, text: str, **_kwargs: object) -> None:
            self.sent.append(text)

        async def run_turn(self) -> SimpleNamespace:
            return SimpleNamespace(
                reason=TurnEndReason.ABORTED.value,
                cancel_cause="user",
            )

    async def scenario() -> tuple[object, _CancelAgent, object]:
        log = await SessionLog.create(
            JsonlStore(tmp_path / "sessions"),
            SystemClock(),
            session_id=new_session_id(),
            cwd=str(tmp_path),
        )
        runtime = SimpleNamespace(
            unified_tasks=svc,
            settings=SimpleNamespace(workspace=str(tmp_path)),
            clock=SystemClock(),
            notice_bus=None,
            approvals=None,
            proactive=None,
            notifications=None,
        )
        agent = _CancelAgent()
        report = await execute_unified_task_round(
            runtime=runtime,
            log=log,
            agent=agent,
            task=svc.get("t1"),
            session_id=log.session_id,
        )
        return report, agent, log

    report, agent, _log = asyncio.run(scenario())
    assert report.disposition.value == "pause"
    stored = svc.get("t1")
    assert stored.status is UnifiedTaskStatus.ACTIVE
    assert stored.run_state == "idle"
    assert agent.sent and "执行对象：A" in agent.sent[0]
    assert "任务目标不应出现在派发消息中" not in agent.sent[0]


def test_r04_unified_task_authority_dedup_and_precise_todo_suppression() -> None:
    task = UnifiedTask(
        id="t1",
        name="t1",
        status=UnifiedTaskStatus.ACTIVE,
        brief=TaskBrief(
            objective="补上退款汇总并交付",
            acceptance=[
                AcceptanceCondition(
                    kind=AcceptanceKind.FILE_EXISTS,
                    path="artifacts/final_delivery.md",
                )
            ],
        ),
        plan=ExecutionPlan(
            mode=PlanMode.DAG,
            steps=(
                PlanStep(id="A", title="汇总退款"),
                PlanStep(id="B", title="交付并回归"),
            ),
        ),
        requirements_version=1,
        requirements_source_seq=5,
    )
    records = {
        "r1": TaskRecord(
            id="r1",
            task_id="t1",
            kind="constraint",
            text="金额使用整数分",
            author="user",
            source=SourceRef(type="user_message", seq=1),
        ),
        "r2": TaskRecord(
            id="r2",
            task_id="t1",
            kind="constraint",
            text="旧验收副本应被权威验收替代",
            source=SourceRef(type="acceptance"),
        ),
    }
    snapshot = TaskSnapshot(current_task_id="t1", records=records)
    mirror_todos = [
        TodoItem(content="汇总退款", status=TodoStatus.IN_PROGRESS),
        TodoItem(content="交付并回归", status=TodoStatus.PENDING),
    ]
    assert todos_mirror_plan(mirror_todos, task) is True
    rendered = render_task_state(
        snapshot,
        current_task_id="t1",
        origin="goal",
        todos=mirror_todos,
        user_request="补上退款汇总并交付",
        unified_task=task,
    )
    core = rendered.core or ""
    assert "目标：" not in core
    assert "验收条件（统一任务权威）：artifacts/final_delivery.md 存在" in core
    assert "旧验收副本应被权威验收替代" not in core
    assert "金额使用整数分" in core
    assert "当前子任务" not in core
    assert "已完成步骤" not in core

    unrelated = [TodoItem(content="准备周报", status=TodoStatus.IN_PROGRESS)]
    assert todos_mirror_plan(unrelated, task) is False
    rendered2 = render_task_state(
        snapshot,
        current_task_id="t1",
        origin="goal",
        todos=unrelated,
        user_request="补上退款汇总并交付",
        unified_task=task,
    )
    assert "当前子任务：准备周报" in (rendered2.core or "")

    message = _ready_dispatch_message(
        task.model_copy(update={"failures": ("等待窗口超时",)}),
        [task.plan.steps[0]],
    )
    assert "统一任务 t1 本轮唤醒" in message
    assert "执行对象：A" in message
    assert "上一轮阻塞：等待窗口超时" in message
    assert "补上退款汇总并交付" not in message
