"""TASK-07 统一任务管理与规划的确定性验收。

覆盖任务书/计划分离、渐进式 DAG、一任务一主会话、子代理协作、后台触发幂等、
主动任务授权、恢复安全与管理接口边界。所有场景用 FrozenClock + 临时目录，无真实等待。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.errors import ErrorCode
from universal_agent.kernel.goal import (
    AcceptanceCondition,
    AcceptanceKind,
)
from universal_agent.kernel.task import (
    PlanMode,
    PlanStep,
    PlanStepStatus,
    TaskActor,
    TaskSource,
    TaskVerification,
    UnifiedTaskStatus,
)
from universal_agent.session.log import SessionLog
from universal_agent.task.runtime import UnifiedTaskSource
from universal_agent.task.service import (
    TaskManagementError,
    UnifiedTaskService,
)
from universal_agent.task.tools.management import build_unified_task_tools
from universal_agent.tool.types import ToolContext

START = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)


def _svc(tmp_path: Path, clock: FrozenClock | None = None) -> UnifiedTaskService:
    return UnifiedTaskService(tmp_path / "unified_tasks.json", clock=clock or FrozenClock(START))


def _step(step_id: str, *deps: str) -> PlanStep:
    return PlanStep(id=step_id, title=f"step {step_id}", depends_on=deps)


def _condition(path: str = "artifact.txt") -> AcceptanceCondition:
    return AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path=path)


def _user_task(svc: UnifiedTaskService, task_id: str = "t1") -> None:
    svc.create(
        task_id,
        task_id,
        f"完成 {task_id}",
        acceptance=[_condition()],
    )


def test_simple_task_needs_no_complex_plan(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    task = svc.create("simple", "简单任务", "把文件写好")
    assert task.status is UnifiedTaskStatus.ACTIVE
    assert task.plan.mode is PlanMode.DIRECT
    assert task.plan.steps == ()
    done = svc.complete("simple", TaskVerification(verified=True, reason="file exists"))
    assert done.status is UnifiedTaskStatus.COMPLETED
    assert done.verification is not None and done.verification.verified


def test_complex_task_splits_and_keeps_making_progress(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc, "complex")
    svc.set_plan("complex", [_step("a"), _step("b", "a"), _step("c", "b")], mode=PlanMode.DAG)
    for step_id in ("a", "b", "c"):
        svc.start_step("complex", step_id)
        svc.advance_step("complex", step_id, f"{step_id} done")
    task = svc.get("complex")
    assert task is not None
    assert task.progress == 1.0
    assert task.stage_results == ("a done", "b done", "c done")
    assert task.status is UnifiedTaskStatus.ACTIVE  # 完成仍需核验


def test_dependency_order_is_respected(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc)
    svc.set_plan("t1", [_step("a"), _step("b", "a"), _step("c", "b")], mode=PlanMode.DAG)
    assert [s.id for s in svc.ready_steps("t1")] == ["a"]
    svc.start_step("t1", "a")
    svc.advance_step("t1", "a", "ok")
    assert [s.id for s in svc.ready_steps("t1")] == ["b"]
    with pytest.raises(TaskManagementError) as exc:
        svc.start_step("t1", "c")
    assert exc.value.code == "TASK_CONFLICT"


def test_independent_steps_can_run_in_parallel(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc)
    svc.set_plan("t1", [_step("a"), _step("b"), _step("join", "a", "b")], mode=PlanMode.DAG)
    assert [s.id for s in svc.ready_steps("t1")] == ["a", "b"]
    svc.start_step("t1", "a", session_id="session-a")
    svc.start_step("t1", "b", session_id="session-b")
    svc.advance_step("t1", "a", "a ok")
    assert [s.id for s in svc.ready_steps("t1")] == []
    svc.advance_step("t1", "b", "b ok")
    assert [s.id for s in svc.ready_steps("t1")] == ["join"]


def test_cycles_and_invalid_references_are_rejected(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc)
    before = svc.get("t1")
    assert before is not None
    with pytest.raises(TaskManagementError) as cycle:
        svc.set_plan("t1", [_step("a", "b"), _step("b", "a")], mode=PlanMode.DAG)
    assert cycle.value.code == "TASK_INVALID_PLAN"
    with pytest.raises(TaskManagementError) as missing:
        svc.set_plan("t1", [_step("a", "ghost")], mode=PlanMode.DAG)
    assert missing.value.code == "TASK_INVALID_PLAN"
    after = svc.get("t1")
    assert after is not None and after.plan == before.plan


def test_brief_change_invalidates_plan_but_preserves_user_acceptance(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc)
    svc.set_plan("t1", [_step("a"), _step("b", "a")], mode=PlanMode.LIGHTWEIGHT)
    original = svc.get("t1")
    assert original is not None
    original_revision = original.brief.revision
    amended = svc.amend_brief(
        "t1",
        objective="改成新的交付目标",
        acceptance=[_condition("new_artifact.txt")],
        reason="用户改需求",
    )
    assert amended.brief.objective == "改成新的交付目标"
    assert amended.brief.acceptance[0].path == "new_artifact.txt"
    assert amended.brief.revision == original_revision + 1
    assert amended.plan.invalidated is True
    assert svc.ready_steps("t1") == []
    with pytest.raises(TaskManagementError) as exc:
        svc.amend_brief("t1", objective="模型偷改", actor=TaskActor.MODEL)
    assert exc.value.code == "TASK_FORBIDDEN"


def test_pause_resume_cancel_archive(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc)
    assert svc.pause("t1").status is UnifiedTaskStatus.PAUSED
    assert svc.resume("t1").status is UnifiedTaskStatus.ACTIVE
    cancelled = svc.cancel("t1", reason="用户取消")
    assert cancelled.status is UnifiedTaskStatus.CANCELLED
    assert cancelled.autonomy.enabled is False
    archived = svc.archive("t1")
    assert archived.status is UnifiedTaskStatus.ARCHIVED
    with pytest.raises(TaskManagementError) as exc:
        svc.set_plan("t1", [_step("x")])
    assert exc.value.code == "TASK_ARCHIVED"


def test_restart_recovery_never_retries_unknown_side_effect(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    svc = _svc(tmp_path, clock)
    _user_task(svc)
    svc.set_plan("t1", [_step("a")])
    svc.start_step("t1", "a", session_id="s1")

    recovered = _svc(tmp_path, clock)
    assert recovered.recover_interrupted() == 0  # 构造时已恢复一次
    task = recovered.get("t1")
    assert task is not None
    assert task.status is UnifiedTaskStatus.BLOCKED
    assert task.plan.steps[0].status is PlanStepStatus.FAILED
    assert "result unknown" in (task.plan.steps[0].failure or "")
    assert recovered.ready_steps("t1") == []
    assert any(entry.action == "recover" for entry in task.history)


def test_one_primary_session_and_task_context_isolation(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc, "t1")
    _user_task(svc, "t2")
    svc.bind_session("t1", "session-1")
    assert svc.bind_session("t1", "session-1").links.primary_session_id == "session-1"
    with pytest.raises(TaskManagementError) as exc:
        svc.bind_session("t1", "session-2")
    assert exc.value.code == "TASK_CONFLICT"
    svc.bind_session("t2", "session-3")
    assert svc.get("t1") is not None and svc.get("t2") is not None
    assert svc.get("t1").links.primary_session_id != svc.get("t2").links.primary_session_id


def test_subagent_result_returned_without_permission_broadening(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    svc.create(
        "parent",
        "父任务",
        "整合结果",
        authorization_ref="auth:parent",
    )
    with pytest.raises(TaskManagementError) as exc:
        svc.create(
            "child-bad",
            "越权子任务",
            "扩大授权",
            parent_id="parent",
            authorization_ref="auth:broader",
        )
    assert exc.value.code == "TASK_FORBIDDEN"
    child = svc.create(
        "child",
        "子任务",
        "独立调查",
        source=TaskSource.SUBAGENT,
        parent_id="parent",
        session_id="child-session",
    )
    assert child.links.authorization_ref == "auth:parent"
    assert child.links.parent_id == "parent"
    parent = svc.report_child("parent", "child", "调查完成", ok=True)
    assert any("child: 调查完成" in result for result in parent.stage_results)
    failed = svc.report_child("parent", "child", "子任务失败", ok=False)
    assert failed.status is UnifiedTaskStatus.BLOCKED


def test_late_child_failure_does_not_revive_cancelled_parent(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    svc.create("parent", "父任务", "取消后等待子任务收尾", actor=TaskActor.USER)
    svc.create(
        "child",
        "子任务",
        "迟到失败",
        source=TaskSource.SUBAGENT,
        parent_id="parent",
        session_id="child-session",
    )
    svc.cancel("parent", reason="user stopped")
    after = svc.report_child("parent", "child", "cancelled child", ok=False)
    assert after.status is UnifiedTaskStatus.CANCELLED
    assert any("child: cancelled child" in item for item in after.stage_results)
    assert after.failures == ()


def test_local_replan_after_step_failure(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc)
    svc.set_plan("t1", [_step("a"), _step("b", "a"), _step("c", "b")], mode=PlanMode.DAG)
    svc.start_step("t1", "a")
    svc.advance_step("t1", "a", "a ok")
    svc.start_step("t1", "b")
    blocked = svc.fail_step("t1", "b", "模型调用失败")
    assert blocked.status is UnifiedTaskStatus.BLOCKED

    replanned = svc.replan("t1", [_step("b2", "a"), _step("c", "b2")], mode=PlanMode.DAG)
    assert replanned.status is UnifiedTaskStatus.ACTIVE
    assert [s.id for s in replanned.plan.steps] == ["a", "b2", "c"]
    assert replanned.plan.steps[0].status is PlanStepStatus.DONE
    assert "模型调用失败" in replanned.failures


def test_failed_node_does_not_block_independent_ready_node(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc)
    svc.set_plan(
        "t1",
        [_step("a"), _step("b", "a"), _step("independent")],
        mode=PlanMode.DAG,
    )
    svc.start_step("t1", "a")
    blocked = svc.fail_step("t1", "a", "a failed")
    assert blocked.status is UnifiedTaskStatus.BLOCKED
    assert [s.id for s in svc.ready_steps("t1")] == ["independent"]
    # BLOCKED 不代表整张图停摆：与失败节点无关的就绪步骤仍可启动。
    resumed = svc.start_step("t1", "independent", session_id="s-independent")
    step = next(s for s in resumed.plan.steps if s.id == "independent")
    assert step.status is PlanStepStatus.RUNNING
    assert step.session_id == "s-independent"


def test_task_context_includes_recent_stage_results(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc)
    svc.set_plan("t1", [_step("a"), _step("b", "a")], mode=PlanMode.DAG)
    svc.bind_session("t1", "session-1")
    svc.start_step("t1", "a")
    svc.advance_step("t1", "a", "前置结论")

    block = UnifiedTaskSource(svc, "session-1", tmp_path).contribute()
    assert block is not None
    assert "近期步骤结果：前置结论" in block.body


def test_trigger_idempotency_across_background_systems(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    scheduler, created = svc.ensure_triggered(
        "sched-1", TaskSource.SCHEDULE, "schedule:42", name="周期任务", objective="定时检查"
    )
    assert created is True
    event, again = svc.ensure_triggered(
        "evt-1", TaskSource.SCHEDULE, "schedule:42", name="重复触发", objective="不应生效"
    )
    assert again is False and event.id == scheduler.id
    heartbeat, hb_created = svc.ensure_triggered(
        "hb-1", TaskSource.SCHEDULE, "heartbeat:9", name="心跳任务", objective="检查进度"
    )
    assert hb_created is True and heartbeat.id != scheduler.id


def test_unauthorized_proactive_task_has_no_execution_path(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    svc.create(
        "proactive",
        "主动探索",
        "收集方向信息",
        source=TaskSource.PROACTIVE,
        actor=TaskActor.MODEL,
    )
    task = svc.get("proactive")
    assert task is not None and task.status is UnifiedTaskStatus.PENDING
    svc.set_plan("proactive", [_step("scan")], mode=PlanMode.DIRECT)
    assert svc.ready_steps("proactive") == []
    svc.propose_autonomy("proactive", "探索日志异常")
    assert svc.get("proactive").autonomy.enabled is False
    with pytest.raises(TaskManagementError) as exc:
        svc.set_autonomy("proactive", enabled=True)
    assert exc.value.code == "TASK_FORBIDDEN"


def test_model_declaration_cannot_bypass_verification(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc)
    declared = svc.complete(
        "t1",
        TaskVerification(verified=True, reason="模型自称完成", source=TaskActor.MODEL),
        actor=TaskActor.MODEL,
    )
    assert declared.verification is not None
    assert declared.verification.verified is False
    assert declared.status is UnifiedTaskStatus.ACTIVE
    verified = svc.complete("t1", TaskVerification(verified=True, reason="核验通过"))
    assert verified.status is UnifiedTaskStatus.COMPLETED


def test_user_can_query_modify_and_close_autonomy(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    svc.create("auto", "自主任务", "持续观察", authorization_ref="auth:auto")
    svc.propose_autonomy("auto", "观察异常", actor=TaskActor.MODEL)
    enabled = svc.set_autonomy("auto", enabled=True, direction="观察性能", max_rounds=3)
    assert enabled.autonomy.enabled is True
    assert enabled.autonomy.direction == "观察性能"
    assert enabled.status is UnifiedTaskStatus.ACTIVE
    closed = svc.set_autonomy("auto", enabled=False)
    assert closed.autonomy.enabled is False
    assert any(entry.action == "set_autonomy" for entry in svc.history("auto"))


def test_history_query_and_archive_stops_proactive_execution(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc)
    svc.set_plan("t1", [_step("a")])
    svc.start_step("t1", "a")
    svc.advance_step("t1", "a", "done")
    svc.complete("t1", TaskVerification(verified=True, reason="核验通过"))
    svc.archive("t1")
    archived = svc.get("t1")
    assert archived is not None and archived.status is UnifiedTaskStatus.ARCHIVED
    assert svc.ready_steps("t1") == []
    actions = [entry.action for entry in svc.history("t1")]
    assert {"create", "set_plan", "start_step", "advance_step", "complete", "archive"} <= set(
        actions
    )


def test_existing_goal_acceptance_contract_is_reused(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    task = svc.create("goal", "复用目标契约", "交付文件", acceptance=[_condition("goal.txt")])
    assert task.brief.acceptance[0].kind is AcceptanceKind.FILE_EXISTS
    assert task.authoritative is True
    with pytest.raises(TaskManagementError) as exc:
        svc.amend_brief("goal", acceptance=[], actor=TaskActor.MODEL)
    assert exc.value.code == "TASK_FORBIDDEN"


async def test_task_manage_get_exposes_stage_results_on_demand(tmp_path: Path) -> None:
    """策略提示只看最近三条，但 get 必须能取回更早的前置结论。"""
    svc = _svc(tmp_path)
    _user_task(svc)
    svc.set_plan("t1", [_step(f"s{i}") for i in range(5)])
    for index in range(5):
        svc.start_step("t1", f"s{index}")
        svc.advance_step("t1", f"s{index}", f"result-{index}", actor=TaskActor.SYSTEM)
    tools = {definition.name: definition for definition in build_unified_task_tools()}
    ctx = ToolContext(
        session_id="session-1",
        turn=1,
        step=1,
        services={"unified_task": svc},
    )
    got = await tools["task_manage"].handler(
        ctx, tools["task_manage"].args_model(action="get", task_id="t1")
    )
    assert got.is_error is False
    assert isinstance(got.value, dict)
    assert [item for item in got.value["stage_results"] if item.startswith("result-")] == [
        f"result-{index}" for index in range(5)
    ]
    assert any(step["result"] == "result-4" for step in got.value["plan"]["steps"])


async def test_tool_surface_enforces_model_boundaries(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc)
    svc.bind_session("t1", "session-1")
    tools = {definition.name: definition for definition in build_unified_task_tools()}
    ctx = ToolContext(
        session_id="session-1",
        turn=1,
        step=1,
        services={"unified_task": svc},
    )

    declared = await tools["task_manage"].handler(
        ctx, tools["task_manage"].args_model(action="declare_complete", task_id="t1")
    )
    assert declared.is_error is False
    assert svc.get("t1").verification.verified is False

    cycle = await tools["task_plan"].handler(
        ctx,
        tools["task_plan"].args_model(
            task_id="t1",
            action="set",
            mode="dag",
            steps=[
                {"id": "a", "depends_on": ["b"]},
                {"id": "b", "depends_on": ["a"]},
            ],
        ),
    )
    assert cycle.is_error is True
    assert svc.get("t1").plan.steps == ()

    forbidden = await tools["task_manage"].handler(
        ctx,
        tools["task_manage"].args_model(
            action="create", task_id="t2", objective="模型自建权威任务"
        ),
    )
    assert forbidden.is_error is False  # 模型可以建轻量任务，但不能设定用户验收条件
    assert svc.get("t2").brief.acceptance == []


# —— F-17：模型不得越权操作其他会话任务 ——


def _tool_ctx(session_id: str, svc: UnifiedTaskService) -> ToolContext:
    return ToolContext(
        session_id=session_id,
        turn=1,
        step=1,
        services={"unified_task": svc},
    )


async def test_model_task_manage_rejects_cross_session_tasks(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc, "other-active")
    svc.bind_session("other-active", "session-other")
    _user_task(svc, "other-paused")
    svc.bind_session("other-paused", "session-other")
    svc.pause("other-paused", actor=TaskActor.USER)
    _user_task(svc, "other-done")
    svc.bind_session("other-done", "session-other")
    svc.complete("other-done", TaskVerification(verified=True, reason="核验通过"))
    tools = {definition.name: definition for definition in build_unified_task_tools()}
    ctx = _tool_ctx("session-1", svc)
    manage = tools["task_manage"]

    denied = [
        await manage.handler(ctx, manage.args_model(action="pause", task_id="other-active")),
        await manage.handler(
            ctx,
            manage.args_model(action="resume", task_id="other-paused"),
        ),
        await manage.handler(ctx, manage.args_model(action="cancel", task_id="other-active")),
        await manage.handler(
            ctx,
            manage.args_model(action="archive", task_id="other-done"),
        ),
        await manage.handler(
            ctx,
            manage.args_model(action="declare_complete", task_id="other-active"),
        ),
        await manage.handler(
            ctx,
            manage.args_model(
                action="propose_autonomy", task_id="other-active", direction="越权方向"
            ),
        ),
        await manage.handler(
            ctx,
            manage.args_model(
                action="bind_session", task_id="other-active", session_id="session-1"
            ),
        ),
    ]
    for outcome in denied:
        assert outcome.is_error is True
        assert outcome.code == str(ErrorCode.TOOL_DENIED)

    active = svc.get("other-active")
    assert active is not None
    assert active.status is UnifiedTaskStatus.ACTIVE
    assert active.verification is None
    assert active.autonomy.direction == ""
    assert active.autonomy.enabled is False
    assert active.links.primary_session_id == "session-other"
    paused = svc.get("other-paused")
    assert paused is not None and paused.status is UnifiedTaskStatus.PAUSED
    done = svc.get("other-done")
    assert done is not None and done.status is UnifiedTaskStatus.COMPLETED

    # 错误码与既有 TASK_FORBIDDEN 拒绝路径一致（同一 tools 错误码体系）。
    _user_task(svc, "own-archived")
    svc.bind_session("own-archived", "session-1")
    svc.complete("own-archived", TaskVerification(verified=True, reason="核验通过"))
    svc.archive("own-archived", actor=TaskActor.USER)
    existing_forbidden = await manage.handler(
        ctx, manage.args_model(action="declare_complete", task_id="own-archived")
    )
    assert existing_forbidden.is_error is True
    assert existing_forbidden.code == str(ErrorCode.TOOL_DENIED)
    assert all(outcome.code == existing_forbidden.code for outcome in denied)

    # 只读路径保留全局可见：list/get 不受归属限制，区分于写操作。
    listed = await manage.handler(ctx, manage.args_model(action="list"))
    assert listed.is_error is False
    assert {"other-active", "other-paused", "other-done"} <= {
        item["id"] for item in listed.value["tasks"]
    }
    fetched = await manage.handler(ctx, manage.args_model(action="get", task_id="other-active"))
    assert fetched.is_error is False
    assert fetched.value["id"] == "other-active"


async def test_model_ownership_guard_only_restricts_model_actor(tmp_path: Path) -> None:
    svc = _svc(tmp_path)
    _user_task(svc, "other")
    svc.bind_session("other", "session-other")
    _user_task(svc, "unbound")

    # 用户/API 与 SYSTEM 入口不受归属校验限制；无会话上下文的受信任调用保持可用。
    assert svc.pause("other", actor=TaskActor.USER, session_id="session-1").status is (
        UnifiedTaskStatus.PAUSED
    )
    assert svc.resume("other", actor=TaskActor.SYSTEM).status is UnifiedTaskStatus.ACTIVE
    assert svc.pause("other", actor=TaskActor.SYSTEM).status is UnifiedTaskStatus.PAUSED

    # MODEL 带会话上下文时：跨会话任务与无归属任务均拒绝。
    with pytest.raises(TaskManagementError) as other_exc:
        svc.resume("other", actor=TaskActor.MODEL, session_id="session-1")
    assert other_exc.value.code == "TASK_FORBIDDEN"
    with pytest.raises(TaskManagementError) as unbound_exc:
        svc.pause("unbound", actor=TaskActor.MODEL, session_id="session-1")
    assert unbound_exc.value.code == "TASK_FORBIDDEN"
    assert svc.get("unbound").status is UnifiedTaskStatus.ACTIVE


async def test_model_owns_current_session_task_and_preserves_cancel_cascade(
    tmp_path: Path,
) -> None:
    svc = _svc(tmp_path)
    tools = {definition.name: definition for definition in build_unified_task_tools()}
    ctx = _tool_ctx("session-1", svc)
    manage = tools["task_manage"]

    created = await manage.handler(
        ctx,
        manage.args_model(
            action="create", task_id="model-created", name="模型任务", objective="本会话任务"
        ),
    )
    assert created.is_error is False
    # 模型创建的轻量任务归属当前会话，不能再被其他会话的模型操作。
    assert svc.get("model-created").links.primary_session_id == "session-1"

    _user_task(svc, "mine")
    svc.bind_session("mine", "session-1")
    paused = await manage.handler(ctx, manage.args_model(action="pause", task_id="mine"))
    assert paused.is_error is False and svc.get("mine").status is UnifiedTaskStatus.PAUSED
    resumed = await manage.handler(ctx, manage.args_model(action="resume", task_id="mine"))
    assert resumed.is_error is False and svc.get("mine").status is UnifiedTaskStatus.ACTIVE
    declared = await manage.handler(
        ctx, manage.args_model(action="declare_complete", task_id="mine", reason="自报完成")
    )
    assert declared.is_error is False
    assert svc.get("mine").verification is not None
    assert svc.get("mine").verification.verified is False

    # 子任务绑定另一个会话：模型取消自己的父任务仍应级联取消子任务。
    svc.create(
        "child",
        "子任务",
        "子代理执行",
        source=TaskSource.SUBAGENT,
        parent_id="mine",
        session_id="child-session",
    )
    cancelled = await manage.handler(ctx, manage.args_model(action="cancel", task_id="mine"))
    assert cancelled.is_error is False
    assert svc.get("mine").status is UnifiedTaskStatus.CANCELLED
    assert svc.get("child").status is UnifiedTaskStatus.CANCELLED

    archived = await manage.handler(ctx, manage.args_model(action="archive", task_id="mine"))
    assert archived.is_error is False
    assert svc.get("mine").status is UnifiedTaskStatus.ARCHIVED


async def test_model_plan_and_brief_writes_reject_other_session_but_reads_stay_global(
    tmp_path: Path,
) -> None:
    svc = _svc(tmp_path)
    _user_task(svc, "other")
    svc.bind_session("other", "session-other")
    svc.set_plan("other", [_step("a")], mode=PlanMode.LIGHTWEIGHT)
    tools = {definition.name: definition for definition in build_unified_task_tools()}
    ctx = _tool_ctx("session-1", svc)

    ready = await tools["task_plan"].handler(
        ctx, tools["task_plan"].args_model(task_id="other", action="ready")
    )
    assert ready.is_error is False
    assert [step["id"] for step in ready.value["steps"]] == ["a"]

    rejected = await tools["task_plan"].handler(
        ctx,
        tools["task_plan"].args_model(
            task_id="other",
            action="set",
            mode="lightweight",
            steps=[{"id": "b"}],
        ),
    )
    assert rejected.is_error is True
    assert rejected.code == str(ErrorCode.TOOL_DENIED)
    started = await tools["task_plan"].handler(
        ctx, tools["task_plan"].args_model(task_id="other", action="start", step_id="a")
    )
    assert started.is_error is True
    assert started.code == str(ErrorCode.TOOL_DENIED)
    task = svc.get("other")
    assert task is not None
    assert [step.id for step in task.plan.steps] == ["a"]
    assert task.plan.steps[0].status is PlanStepStatus.PENDING

    proposal = await tools["task_propose_brief_change"].handler(
        ctx,
        tools["task_propose_brief_change"].args_model(
            task_id="other",
            objective="越权改写",
            reason="越权",
            source_event_seq=0,
        ),
    )
    assert proposal.is_error is True
    assert proposal.code == str(ErrorCode.TOOL_DENIED)
    assert svc.get("other").brief.objective == "完成 other"
    assert svc.get("other").brief_change_proposal is None


def test_model_advance_only_declares_step_completion(tmp_path: Path) -> None:
    """P1-5：模型 advance 只能声明步骤完成，不能自证 DONE/进度。"""
    svc = _svc(tmp_path)
    _user_task(svc)
    svc.set_plan("t1", [_step("a")])
    svc.start_step("t1", "a")

    declared = svc.advance_step("t1", "a", "model says done", actor=TaskActor.MODEL)
    step = declared.plan.steps[0]
    assert step.status is PlanStepStatus.RUNNING, "模型声明不得把步骤标 DONE"
    assert step.declared_result == "model says done"
    assert step.result is None
    assert declared.progress == 0.0, "模型声明不得推进进度"

    # 权威核验（SYSTEM）才置 DONE。
    verified = svc.advance_step("t1", "a", "verified", actor=TaskActor.SYSTEM)
    assert verified.plan.steps[0].status is PlanStepStatus.DONE
    assert verified.progress == 1.0


def test_default_advance_step_is_system_authority(tmp_path: Path) -> None:
    """service 默认 actor=SYSTEM 是内部权威原语，只有模型工具显式传 MODEL 才降级为声明。"""
    svc = _svc(tmp_path)
    _user_task(svc)
    svc.set_plan("t1", [_step("a")])
    svc.start_step("t1", "a")
    done = svc.advance_step("t1", "a", "ok")
    assert done.plan.steps[0].status is PlanStepStatus.DONE


# —— FIX-02：只读工具不得充当本轮生成证据 ——


async def _task_session_log(tmp_path: Path, *, session_id: str | None = None) -> SessionLog:
    from universal_agent.kernel.ids import SessionId, new_session_id
    from universal_agent.session.store import JsonlStore

    store = JsonlStore(tmp_path / "sessions")
    sid = SessionId(session_id) if session_id is not None else new_session_id()
    if store.session_dir(sid).exists():
        return await SessionLog.load(store, FrozenClock(START), sid)
    return await SessionLog.create(
        store,
        FrozenClock(START),
        session_id=sid,
        cwd=str(tmp_path),
    )


async def test_read_only_tool_cannot_prove_fresh_generation(tmp_path: Path) -> None:
    """反例：reports/net.md 原已存在且内容与验收条件一致，模型只 read_file 就声明完成。

    只读成功调用（danger=read）不得投影成 CREATED/UPDATED/EXECUTED 证据，
    本轮新鲜度核验必须保持未通过；对照地，write 档位成功写入（即使重写同内容）
    凭可信执行证据通过核验（FIX-02 要求 9）。

    CLOSE-01 追加反例：写到其他目录下同名文件、正文参数含目标路径、
    实际执行状态缺失/未执行、pre-execute 改写后目标不符——均不得通过。

    注：CLOSE-01 轮按任务书未运行（不新增测试预算），待负责人统一安排执行。
    """
    from universal_agent.kernel.task import ExecutionEvidence
    from universal_agent.model.types import (
        TextBlock,
        ToolResultMessage,
    )
    from universal_agent.session.events import TurnEndReason

    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "net.md").write_text("final", encoding="utf-8")
    svc = _svc(tmp_path)
    svc.create(
        "t1",
        "重算报告",
        "重新计算订单并重新生成 reports/net.md",
        deliverables=["reports/net.md"],
        acceptance=[
            AcceptanceCondition(
                kind=AcceptanceKind.FILE_EQUALS, path="reports/net.md", value="final"
            )
        ],
        workspace=str(tmp_path),
    )
    svc.activate_for_session("t1", "s1")
    log = await _task_session_log(tmp_path)
    # 本任务 turn：只读调用，成功返回。
    log.turn_start(1, task_id="t1", trigger="driver")
    log.tool_call("c1", "read_file", {"path": "reports/net.md"}, turn=1, step=1, danger="read")
    log.tool_result(
        ToolResultMessage(tool_call_id="c1", content=[TextBlock(text="final")], is_error=False),
        code="OK",
        execution="executed",
    )
    log.turn_end(1, TurnEndReason.COMPLETED)
    svc.record_session_events("t1", log.events)
    assert svc.execution_evidence_for("t1", "reports/net.md") is ExecutionEvidence.UNKNOWN
    verification = svc.evaluate_task_verification("t1", workspace=tmp_path, require_fresh=True)
    assert not verification.verified, "只读旧文件不得满足本轮生成证据"

    # 反例 CLOSE-01-a：写到 backup/ 下的同名文件——路径后缀相同但不是目标。
    (tmp_path / "backup" / "reports").mkdir(parents=True)
    log.turn_start(2, task_id="t1", trigger="driver")
    log.tool_call(
        "c2",
        "write_file",
        {"path": "backup/reports/net.md"},
        turn=2,
        step=1,
        danger="write",
        target_args=["path"],
    )
    log.tool_result(
        ToolResultMessage(tool_call_id="c2", content=[TextBlock(text="wrote")], is_error=False),
        code="OK",
        execution="executed",
    )
    log.turn_end(2, TurnEndReason.COMPLETED)
    svc.record_session_events("t1", log.events)
    assert svc.execution_evidence_for("t1", "reports/net.md") is ExecutionEvidence.UNKNOWN, (
        "写 backup/ 下同名文件不得充当 reports/net.md 的生成证据"
    )

    # 反例 CLOSE-01-b：写 notes.txt，content 正文里恰好出现目标路径字符串。
    log.turn_start(3, task_id="t1", trigger="driver")
    log.tool_call(
        "c3",
        "write_file",
        {"path": "notes.txt", "content": "reports/net.md"},
        turn=3,
        step=1,
        danger="write",
        target_args=["path"],
    )
    log.tool_result(
        ToolResultMessage(tool_call_id="c3", content=[TextBlock(text="wrote")], is_error=False),
        code="OK",
        execution="executed",
    )
    log.turn_end(3, TurnEndReason.COMPLETED)
    svc.record_session_events("t1", log.events)
    assert svc.execution_evidence_for("t1", "reports/net.md") is ExecutionEvidence.UNKNOWN, (
        "正文参数包含目标路径字符串不得充当生成证据"
    )

    # 反例 CLOSE-01-c：目标文件确实被写，但实际执行状态缺失（旧日志语义）→ 保守。
    log.turn_start(4, task_id="t1", trigger="driver")
    log.tool_call(
        "c4",
        "write_file",
        {"path": "reports/net.md"},
        turn=4,
        step=1,
        danger="write",
        target_args=["path"],
    )
    log.tool_result(
        ToolResultMessage(tool_call_id="c4", content=[TextBlock(text="wrote")], is_error=False),
        code="OK",
    )
    log.turn_end(4, TurnEndReason.COMPLETED)
    svc.record_session_events("t1", log.events)
    assert svc.execution_evidence_for("t1", "reports/net.md") is ExecutionEvidence.UNKNOWN, (
        "缺少实际执行状态的写调用不得作为本轮生成证据"
    )

    # 对照组：write 档位、声明目标、确认实际执行（内容与基线相同也允许——重写同
    # 内容是合法交付）。
    log.turn_start(5, task_id="t1", trigger="driver")
    log.tool_call(
        "c5",
        "write_file",
        {"path": "reports/net.md"},
        turn=5,
        step=1,
        danger="write",
        target_args=["path"],
    )
    log.tool_result(
        ToolResultMessage(tool_call_id="c5", content=[TextBlock(text="wrote")], is_error=False),
        code="OK",
        execution="executed",
        arguments={"path": "reports/net.md"},
    )
    log.turn_end(5, TurnEndReason.COMPLETED)
    svc.record_session_events("t1", log.events)
    assert svc.execution_evidence_for("t1", "reports/net.md") is ExecutionEvidence.UPDATED
    verified = svc.evaluate_task_verification("t1", workspace=tmp_path, require_fresh=True)
    assert verified.verified


# —— FIX-01：无计划新任务首次进入 Agent Loop ——


class _StubInbox:
    def pending(self) -> int:
        return 0


class _StubAgent:
    """只实现 execute_unified_task_round 用到的 Agent 表面。"""

    def __init__(self, service: object, task_id: str, *, plan_on_turn: bool) -> None:
        from universal_agent.agent.loop import AgentStatus

        self.status = AgentStatus.IDLE
        self.inbox = _StubInbox()
        self.sent: list[str] = []
        self._service = service
        self._task_id = task_id
        self._plan_on_turn = plan_on_turn

    def send(self, text: str, **_kwargs: object) -> None:
        self.sent.append(text)

    async def run_turn(self) -> None:
        if self._plan_on_turn:
            self._service.set_plan(self._task_id, [_step("a")])


async def _run_unified_round(
    tmp_path: Path, svc: object, agent: object, task_id: str = "t1"
) -> object:
    from types import SimpleNamespace

    from universal_agent.bootstrap.persistent import execute_unified_task_round

    runtime = SimpleNamespace(unified_tasks=svc, settings=SimpleNamespace(workspace=str(tmp_path)))
    return await execute_unified_task_round(
        runtime=runtime,
        log=await _task_session_log(tmp_path, session_id="s1"),
        agent=agent,
        task=svc.get(task_id),
        session_id="s1",
    )


async def test_planless_round_rejects_unbound_session_without_using_budget(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from universal_agent.task.rounds import execute_unified_task_round

    svc = _svc(tmp_path)
    task = svc.create("t1", "新任务", "整理资料并生成摘要", workspace=str(tmp_path))
    svc.activate_for_session("t1", "s1")
    agent = _StubAgent(svc, "t1", plan_on_turn=False)
    wrong_log = await _task_session_log(tmp_path)
    report = await execute_unified_task_round(
        runtime=SimpleNamespace(
            unified_tasks=svc, settings=SimpleNamespace(workspace=str(tmp_path))
        ),
        log=wrong_log,
        agent=agent,
        task=task,
        session_id="s1",
    )
    assert not report.ran
    assert not agent.sent
    assert task.round_budget.used == 0 and not task.dispatch_pending
    assert not any(entry.action.startswith("dispatch_") for entry in task.history)


async def test_planless_task_first_execution_and_wait_input_cycle(tmp_path: Path) -> None:
    """FIX-01 合并节点：无预建计划的合法新任务第一次驱动即进入 Agent Loop，无需新用户消息；
    模型不作为时不无限重复派发（结构化等待），新 USER_MESSAGE 出现后 sweep 恢复驱动。"""
    from universal_agent.task.rounds import (
        _has_user_input_since,
        _unified_run_state_ready,
    )

    # 第一段：首次驱动派发进 Loop，模型在 Loop 内提交的计划被保存。
    svc = _svc(tmp_path)
    svc.create("t1", "新任务", "整理资料并生成摘要", workspace=str(tmp_path))
    svc.activate_for_session("t1", "s1")
    agent = _StubAgent(svc, "t1", plan_on_turn=True)
    report = await _run_unified_round(tmp_path, svc, agent)
    assert report.ran
    assert agent.sent, "无计划任务必须被派发进 Agent Loop"
    assert "整理资料并生成摘要" in agent.sent[0]
    task = svc.get("t1")
    assert task is not None and task.plan.steps, "模型在 Loop 内提交的计划必须被保存"
    assert any(entry.action == "dispatch_first_execution" for entry in task.history)
    assert svc.dispatch_watermark("t1", "dispatch_first_execution") is not None

    # 第二段：已派发过首次执行、模型既没计划也没完成、无新用户输入 → 结构化等待。
    svc.create("t2", "空转防护", "目标明确但模型不作为", workspace=str(tmp_path))
    svc.activate_for_session("t2", "s1")
    idle_agent = _StubAgent(svc, "t2", plan_on_turn=False)
    first = await _run_unified_round(tmp_path, svc, idle_agent, task_id="t2")
    assert first.ran and len(idle_agent.sent) == 1
    task2 = svc.get("t2")
    assert task2 is not None and not task2.plan.steps
    # 第二次驱动：水位未变、无新 USER_MESSAGE → 不再派发，进入 WAIT_INPUT。
    second = await _run_unified_round(tmp_path, svc, idle_agent, task_id="t2")
    assert not second.ran
    assert len(idle_agent.sent) == 1, "不得无限重复派发空转"
    task2 = svc.get("t2")
    assert task2 is not None and task2.run_state == "wait_input"
    # 释放谓词：新 USER_MESSAGE 出现后 sweep 恢复驱动。
    watermark = svc.dispatch_watermark("t2", "dispatch_first_execution") or 0
    empty_log = await _task_session_log(tmp_path, session_id="s1")
    assert svc.dispatch_watermark("t2", "dispatch_") is not None
    assert not _has_user_input_since(empty_log, watermark)
    assert not _unified_run_state_ready(svc, task2, empty_log)
    reply_log = await _task_session_log(tmp_path, session_id="s1")
    reply_log.user_message("补充信息：……")
    assert _has_user_input_since(reply_log, watermark)
    assert _unified_run_state_ready(svc, task2, reply_log)


# —— F-19：任务常驻表/事件投影有上限，终态任务归档而非删除 ——


def test_task_service_bounds_resident_tasks_and_archives_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("universal_agent.task.service.MAX_RESIDENT_TASKS", 3)
    monkeypatch.setattr("universal_agent.task.service.MAX_ARCHIVED_TASKS", 2)
    svc = _svc(tmp_path)
    task_ids = [f"t{index}" for index in range(5)]
    for task_id in task_ids:
        svc.create(task_id, task_id, f"完成 {task_id}")

    # 非终态任务永不逐出：超上限也全部留在常驻表（执行、恢复、取消级联依赖内存对象）。
    assert set(svc._tasks) == set(task_ids)

    for task_id in task_ids:
        svc.complete(task_id, TaskVerification(verified=True, reason="done"))

    assert len(svc._tasks) == 3
    archived_ids = [task_id for task_id in task_ids if task_id not in svc._tasks]
    assert len(archived_ids) == 2
    assert (tmp_path / "unified_tasks.json.archive.jsonl").exists()

    # 归档而非删除：全部任务仍可查询，历史完整，列表覆盖常驻 + 内存归档。
    for task_id in task_ids:
        task = svc.get(task_id)
        assert task is not None and task.status is UnifiedTaskStatus.COMPLETED
        assert svc.history(task_id)
    assert {task.id for task in svc.list_tasks()} == set(task_ids)

    # 终态后的通知态/运行态回写不能因归档而 TASK_NOT_FOUND（终态结算链路依赖）。
    target = archived_ids[0]
    svc.set_notify_state(target, "delivered", reason="test")
    svc.set_run_state(target, "done", reason="terminal")
    updated = svc.get(target)
    assert updated is not None
    assert updated.notify_state == "delivered" and updated.run_state == "done"

    # 重启：主表只留常驻任务，归档（含回写后的最新状态）从归档文件恢复，历史不丢。
    reopened = _svc(tmp_path)
    assert len(reopened._tasks) == 3
    restored = reopened.get(target)
    assert restored is not None
    assert restored.status is UnifiedTaskStatus.COMPLETED
    assert restored.notify_state == "delivered" and restored.run_state == "done"
    assert reopened.history(target)
    assert {task.id for task in reopened.list_tasks()} == set(task_ids)

    # 已归档 ID 仍占用历史身份，不能被重新创建覆盖。
    with pytest.raises(TaskManagementError) as exc_info:
        reopened.create(target, target, "重复创建")
    assert exc_info.value.code == "TASK_EXISTS"

    # 归档任务仍支持显式归档操作（终态 → ARCHIVED），且持久化到归档最新行。
    archived = reopened.archive(target, actor=TaskActor.USER)
    assert archived.status is UnifiedTaskStatus.ARCHIVED
    assert reopened.history(target)[-1].action == "archive"


def test_task_event_projections_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("universal_agent.task.service.MAX_TASK_EVENT_PROJECTIONS", 2)
    svc = _svc(tmp_path)
    for task_id in ("a", "b", "c"):
        svc.record_session_events(task_id, ())

    assert list(svc._task_events) == ["b", "c"]
    # 重新喂入会刷新位置（LRU）：热点任务投影不被误淘汰，会话日志可随时重喂恢复。
    svc.record_session_events("b", ())
    assert list(svc._task_events) == ["c", "b"]
