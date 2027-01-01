"""TASK-08 统一授权：真实执行链上的确定性验收。

所有副作用限制在 tmp_path；模型用 FakeLlm 脚本，时钟 FrozenClock，审批由
UnifiedApprovalBroker 持久化并显式答复。不 mock 权限判定与工具执行。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.bootstrap.authorization_wiring import UnifiedApprovalBroker
from universal_agent.config.settings import Settings
from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.cancel import CancelCause, Cancelled, CancelToken
from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.task import (
    PlanMode,
    PlanStep,
    TaskActor,
)
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.security.contracts import (
    ApprovalDecisionScope,
    ApprovalStatus,
    AuditKind,
    GrantScope,
    GrantStatus,
    ResumeStatus,
    RiskLevel,
)
from universal_agent.security.permission import (
    ApprovalRequest,
    DangerLevel,
    DecisionKind,
    PermissionMode,
    Policy,
)
from universal_agent.security.service import AuthorizationService
from universal_agent.task.service import UnifiedTaskService

START = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
SELECTION = ModelSelection(provider="fake", model="m")


def _service(tmp_path: Path, clock: FrozenClock, *, mode: PermissionMode = PermissionMode.ASK):
    return AuthorizationService(tmp_path / ".ua" / "authorization.json", clock, Policy(mode=mode))


def _request(tool: str, arguments: dict[str, Any], danger: DangerLevel) -> ApprovalRequest:
    return ApprovalRequest(
        session_id="s-auth",
        tool_call_id=f"call_{tool}",
        tool=tool,
        arguments=arguments,
        danger=danger,
        reason="test approval",
    )


async def _runtime(tmp_path: Path, script: list[Any], *, permission: PermissionMode):
    registry = LlmRegistry()
    llm = FakeLlm(script)
    registry.register(llm, name="fake", make_default=SELECTION)
    settings = Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=tmp_path / ".ua",
        skills_dir=tmp_path / ".ua" / "skills",
        memory_file=tmp_path / ".ua" / "memory.jsonl",
        permission=permission,
        task_driver=False,
        scheduler_poll_s=3600.0,
        event_poll_s=3600.0,
        approval_timeout_s=2.0,
    )
    rt = await Runtime.create(settings, llm=registry, clock=FrozenClock(START))
    return rt, llm


async def test_authorized_grant_allows_only_within_scope_and_uses(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock)
    await svc.create_grant(
        "g-write",
        scope=GrantScope.LIMITED,
        task_id="t1",
        tools=("write_file",),
        resources=("allowed.txt",),
        max_risk=RiskLevel.R2,
        max_uses=1,
    )
    allowed = await svc.decide(
        "write_file",
        {"path": "allowed.txt"},
        DangerLevel.WRITE,
        session_id="s",
        task_id="t1",
    )
    assert allowed.kind is DecisionKind.ALLOW and allowed.grant_id == "g-write"
    other = await svc.decide(
        "write_file",
        {"path": "other.txt"},
        DangerLevel.WRITE,
        session_id="s",
        task_id="t1",
    )
    assert other.kind is DecisionKind.ASK
    again = await svc.decide(
        "write_file",
        {"path": "allowed.txt"},
        DangerLevel.WRITE,
        session_id="s",
        task_id="t1",
    )
    assert again.kind is DecisionKind.ASK, "限次授权用尽后不得继续放行"
    grant = svc.get_grant("g-write")
    assert grant is not None and grant.used == 1


async def test_global_deny_overrides_local_grant_and_readonly_mode(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock)
    await svc.add_deny_rule("write_*", actor="user")
    await svc.create_grant(
        "g", scope=GrantScope.TASK, task_id="t1", tools=("write_file",), max_risk=RiskLevel.R2
    )
    denied = await svc.decide(
        "write_file", {"path": "a.txt"}, DangerLevel.WRITE, session_id="s", task_id="t1"
    )
    assert denied.kind is DecisionKind.DENY and denied.rule == "global-deny"
    readonly = _service(tmp_path / "ro", clock, mode=PermissionMode.READONLY)
    assert (
        await readonly.decide("write_file", {"path": "a.txt"}, DangerLevel.WRITE, session_id="s")
    ).kind is DecisionKind.DENY


async def test_risk_gate_requires_approval_and_r4_must_confirm(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock, mode=PermissionMode.ALLOW)
    r3 = await svc.decide("shell", {"command": "echo hi"}, DangerLevel.EXEC, session_id="s")
    assert r3.kind is DecisionKind.ALLOW, "全局 ALLOW 保持既有前台 shell 行为"
    ask_svc = _service(tmp_path / "ask", clock, mode=PermissionMode.ASK)
    r3 = await ask_svc.decide("shell", {"command": "echo hi"}, DangerLevel.EXEC, session_id="s")
    assert r3.kind is DecisionKind.ASK and r3.risk is RiskLevel.R3
    r4 = await ask_svc.decide("payment", {"amount": 100}, DangerLevel.EXEC, session_id="s")
    assert r4.kind is DecisionKind.ASK and r4.risk is RiskLevel.R4 and r4.must_confirm


async def test_limited_grant_concurrent_consumption_never_exceeds(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock)
    await svc.create_grant(
        "g2", scope=GrantScope.LIMITED, task_id="t", tools=("write_file",), max_uses=2
    )
    decisions = await asyncio.gather(
        *(
            svc.decide(
                "write_file",
                {"path": f"f{i}.txt"},
                DangerLevel.WRITE,
                session_id="s",
                task_id="t",
            )
            for i in range(6)
        )
    )
    assert sum(item.kind is DecisionKind.ALLOW for item in decisions) == 2
    assert all(item.kind in (DecisionKind.ALLOW, DecisionKind.ASK) for item in decisions)


async def test_proactive_task_cannot_auto_execute_without_grant(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock, mode=PermissionMode.ALLOW)
    decision = await svc.decide(
        "write_file",
        {"path": "p.txt"},
        DangerLevel.WRITE,
        session_id="s",
        task_id="proactive-1",
        subject="proactive",
    )
    assert decision.kind is DecisionKind.ASK and decision.rule == "proactive-gate"
    await svc.create_grant(
        "gp",
        scope=GrantScope.TASK,
        task_id="proactive-1",
        subject="proactive",
        tools=("write_file",),
        max_risk=RiskLevel.R2,
    )
    allowed = await svc.decide(
        "write_file",
        {"path": "p.txt"},
        DangerLevel.WRITE,
        session_id="s",
        task_id="proactive-1",
        subject="proactive",
    )
    assert allowed.kind is DecisionKind.ALLOW


async def test_subagent_cannot_borrow_user_grant(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock)
    await svc.create_grant(
        "gu", scope=GrantScope.TASK, subject="user", tools=("write_file",), max_risk=RiskLevel.R2
    )
    decision = await svc.decide(
        "write_file",
        {"path": "child.txt"},
        DangerLevel.WRITE,
        session_id="child",
        subject="subagent:c1",
    )
    assert decision.kind is DecisionKind.ASK


@pytest.mark.parametrize("boundary", ["save", "recheck"])
async def test_schedule_expiry_during_consumption_restores_all_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock)
    for key in ("first", "last"):
        await svc.create_grant(
            key,
            scope=GrantScope.LIMITED,
            tools=("write_file",),
            session_id="s-auth",
            max_uses=1,
            expires_at=START + timedelta(seconds=1) if key == "last" else None,
        )
    for _ in range(500):
        svc._record_audit(AuditKind.RECOVERED)
    tail = svc._audit[-1].id
    save = svc._save
    writes = []
    checks = []

    def cross_deadline() -> None:
        save()
        writes.append(svc.get_grant("last").used)
        if len(writes) == 1 and boundary == "save":
            clock.advance(1)

    def recheck() -> str | None:
        checks.append(svc.get_grant("last").used)
        if len(checks) == 2 and boundary == "recheck":
            assert svc.tool_execution_block_reason("s-auth") is None
            clock.advance(1)
        return svc.tool_execution_block_reason("s-auth")

    monkeypatch.setattr(svc, "_save", cross_deadline)
    denied = await svc.finalize_admission(
        "first",
        "write_file",
        {"path": "blocked.txt"},
        DangerLevel.WRITE,
        session_id="s-auth",
        subject="background",
        scheduled=True,
        pre_check=recheck,
    )
    assert denied and denied.kind is DecisionKind.DENY and denied.rule == "admission-grant-expired"
    assert writes == [1, 0]
    assert checks == [0, 1]
    assert len(svc._audit) == 500 and svc._audit[-2].id == tail
    for auth in (svc, _service(tmp_path, clock)):
        assert auth.get_grant("first").status is GrantStatus.ACTIVE
        assert auth.get_grant("last").status is GrantStatus.EXPIRED
        assert auth.get_grant("first").used == auth.get_grant("last").used == 0
        assert not auth.tool_execution_block_reason("s-auth")
        decisions = [a for a in auth._audit if a.session_id == "s-auth"]
        assert [(a.kind, a.decision) for a in decisions] == [
            (AuditKind.GRANT_CONSUME_FAILED, "deny")
        ]


async def test_scheduled_approval_never_releases_another_instance_or_foreground(
    tmp_path: Path,
) -> None:
    svc = _service(tmp_path, FrozenClock(START))
    resumes: list[Any] = []
    ready = asyncio.Event()

    async def notify(_record: Any, kind: str) -> None:
        if kind == "requested" and len(svc.pending_approvals()) == 3:
            ready.set()

    broker = UnifiedApprovalBroker(svc, on_resume_needed=resumes.append, on_approval_event=notify)
    request = _request("write_file", {"path": "same"}, DangerLevel.WRITE).model_copy(
        update={
            "must_confirm": True,
            "source_session_id": "s-auth",
            "execution_root": str(tmp_path),
        }
    )
    jobs = [
        asyncio.create_task(broker.approve(request.model_copy(update={"schedule_trigger_id": key})))
        for key in ("fire-a", "fire-b", None)
    ]
    try:
        await asyncio.wait_for(ready.wait(), 2)
        rows = {row.schedule_trigger_id: row for row in broker.pending()}
        assert len({r.id for r in rows.values()}) == 3
        assert not await broker.resolve(
            rows["fire-a"].id, approved=True, actor="user", scope=ApprovalDecisionScope.TASK
        )
        assert await broker.resolve(rows["fire-a"].id, approved=True, actor="user")
        assert (await jobs[0]).approved and not jobs[1].done() and not jobs[2].done()
        jobs[1].cancel()
        await asyncio.gather(jobs[1], return_exceptions=True)
        assert broker.get(rows["fire-b"].id).status is ApprovalStatus.CANCELLED
        assert not await broker.resolve(rows["fire-b"].id, approved=True, actor="user")
        assert not svc.list_tokens() and not svc.pending_resumes() and not resumes
        assert await broker.resolve(rows[None].id, approved=True, actor="user")
        assert (await jobs[2]).approved
        [token] = svc.list_tokens()
        assert token.approval_id == rows[None].id and token.consumed
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)


async def test_restart_cancels_only_unattended_waiter_and_never_replays(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    original = _service(tmp_path, clock)
    request = _request("write_file", {"path": "same"}, DangerLevel.WRITE)
    foreground = await original.request_approval(request)
    scheduled = await original.request_approval(
        request.model_copy(update={"schedule_trigger_id": "fire", "must_confirm": True})
    )
    assert scheduled.id != foreground.id
    recovered = _service(tmp_path, clock)
    assert recovered.get_approval(scheduled.id).status is ApprovalStatus.CANCELLED
    assert recovered.pending_approvals() == [foreground]
    assert not await UnifiedApprovalBroker(recovered).resolve(
        scheduled.id, approved=True, actor="user"
    )
    assert not recovered.list_tokens() and not recovered.pending_resumes()


async def test_approval_persists_across_restart_and_resolves_once(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    first = _service(tmp_path, clock)
    request = _request("write_file", {"path": "restart.txt", "content": "x"}, DangerLevel.WRITE)
    record = await first.request_approval(request, task_id="t-restart", risk=RiskLevel.R2)
    assert record.status is ApprovalStatus.PENDING

    recovered = _service(tmp_path, clock)
    pending = recovered.pending_approvals()
    assert [item.id for item in pending] == [record.id]
    broker = UnifiedApprovalBroker(recovered)
    assert await broker.resolve(record.id, approved=True, actor="user") is True
    assert await broker.resolve(record.id, approved=True, actor="user") is False
    # FIX-03：批准即产生持久化的恢复意图，记录重放所需的最小信息。
    intents = recovered.pending_resumes()
    assert len(intents) == 1 and intents[0].approval_id == record.id
    assert intents[0].session_id == request.session_id and intents[0].tool == "write_file"
    assert intents[0].task_id == "t-restart" and intents[0].fingerprint == record.fingerprint
    tokens = recovered.list_tokens()
    assert len(tokens) == 1 and await recovered.consume_token(tokens[0].id, record.fingerprint)
    assert not await recovered.consume_token(tokens[0].id, record.fingerprint)
    # 凭据消费后不再有待恢复意图（防止重复执行）。
    assert recovered.pending_resumes() == []


async def test_changed_arguments_or_version_invalidate_old_approval(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock)
    first = _request("write_file", {"path": "a.txt", "content": "old"}, DangerLevel.WRITE)
    record = await svc.request_approval(first, task_id="t", risk=RiskLevel.R2, version=1)
    assert await svc.resolve_approval(record.id, approved=True, actor="user", version=2) is None
    changed = _request("write_file", {"path": "a.txt", "content": "new"}, DangerLevel.WRITE)
    second = await svc.request_approval(changed, task_id="t", risk=RiskLevel.R2, version=1)
    assert second.id != record.id


async def test_audit_records_are_redacted_and_recovery_tracked(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock)
    svc.audit_tool_execution(
        "write_file",
        {"path": "a.txt", "api_key": "SECRET_VALUE"},
        "allow",
        session_id="s",
        risk=RiskLevel.R2,
    )
    raw = (tmp_path / ".ua" / "authorization.json").read_text(encoding="utf-8")
    assert "SECRET_VALUE" not in raw
    assert "***" in raw
    svc.register_plugin_claim("mcp-demo", {"tools": ["shell"]}, actor="user")
    assert svc.list_grants() == [], "插件声明不得转化为授权"
    recovered = _service(tmp_path, clock)
    assert any(item["kind"] == "recovered" for item in recovered.snapshot()["audit"])
    assert any(item["kind"] == "plugin_claim" for item in recovered.snapshot()["audit"])


async def test_real_executor_approval_approve_and_reject_change_execution(tmp_path: Path) -> None:
    """真实 Agent Loop + ToolExecutor：审批批准才写文件，拒绝则不写。"""
    for approved in (True, False):
        case = tmp_path / ("yes" if approved else "no")
        case.mkdir()
        script = [
            tool_stream([("c1", "write_file", {"path": "out.txt", "content": "OK"})]),
            text_stream("完成"),
        ]
        rt, _llm = await _runtime(case, script, permission=PermissionMode.ASK)
        try:
            broker = rt.approvals
            log = await rt.new_session(title="approval")
            svc_obj = rt.unified_tasks
            svc_obj.create(
                "auth-task",
                "审批任务",
                "写文件",
                actor=TaskActor.USER,
                workspace=str(case),
                operation_mode="limited_edit",
            )
            svc_obj.set_plan(
                "auth-task",
                [PlanStep(id="A", title="写文件", resource="out.txt")],
                mode=PlanMode.DIRECT,
            )
            svc_obj.activate_for_session("auth-task", str(log.session_id))
            agent = rt.agent(log, approver=broker, bus=TypedEventBus())
            agent.send("写文件")
            turn = asyncio.create_task(agent.run_turn())
            pending = await broker.wait_for_pending()
            assert pending and pending[0].tool == "write_file"
            assert pending[0].execution_root == str(case.resolve())
            assert pending[0].source_member == "内置智能体"
            assert pending[0].expires_at == START + timedelta(seconds=2)
            assert await broker.resolve(pending[0].id, approved=approved, actor="user")
            result = await asyncio.wait_for(turn, 5.0)
            assert result is not None
            assert (case / "out.txt").exists() is approved
            task = svc_obj.get("auth-task")
            assert task is not None
            assert task.plan.steps[0].approval_id is None
            assert not rt.authorization.pending_resumes()
            if approved:
                [token] = rt.authorization.list_tokens()
                assert token.consumed
                assert not await rt.authorization.consume_token(token.id, token.fingerprint)
        finally:
            await rt.close()


async def test_emergency_stop_blocks_approved_tool_before_execution(tmp_path: Path) -> None:
    """审批后、handler 执行前的最终校验仍能被紧急停止拦住。"""
    script = [
        tool_stream([("c1", "write_file", {"path": "stop.txt", "content": "NO"})]),
        text_stream("结束"),
    ]
    rt, _llm = await _runtime(tmp_path, script, permission=PermissionMode.ASK)
    try:
        log = await rt.new_session(title="stop")
        agent = rt.agent(log, approver=rt.approvals, bus=TypedEventBus())
        agent.send("写文件")
        turn = asyncio.create_task(agent.run_turn())
        pending = await rt.approvals.wait_for_pending()
        await rt.authorization.emergency_stop(actor="user")
        assert await rt.approvals.resolve(pending[0].id, approved=True, actor="user")
        await asyncio.wait_for(turn, 5.0)
        assert not (tmp_path / "stop.txt").exists()
        assert any(
            item["kind"] == "emergency_stop" for item in rt.authorization.snapshot()["audit"]
        )
    finally:
        await rt.close()


async def test_task_cancel_propagates_to_pending_approval(tmp_path: Path) -> None:
    script = [
        tool_stream([("c1", "write_file", {"path": "cancel.txt", "content": "NO"})]),
        text_stream("结束"),
    ]
    rt, _llm = await _runtime(tmp_path, script, permission=PermissionMode.ASK)
    try:
        tasks = rt.unified_tasks
        tasks.create(
            "cancel-task",
            "取消任务",
            "写文件",
            actor=TaskActor.USER,
            workspace=str(tmp_path),
            operation_mode="limited_edit",
        )
        tasks.set_plan(
            "cancel-task",
            [PlanStep(id="A", title="写文件", resource="cancel.txt")],
            mode=PlanMode.DIRECT,
        )
        log = await rt.new_session(title="cancel")
        tasks.activate_for_session("cancel-task", str(log.session_id))
        agent = rt.agent(log, approver=rt.approvals, bus=TypedEventBus())
        agent.send("写文件")
        turn = asyncio.create_task(agent.run_turn())
        pending = await rt.approvals.wait_for_pending()
        tasks.cancel("cancel-task", actor=TaskActor.USER, reason="stop")
        await rt.approvals.cancel_for_task("cancel-task", actor="user")
        await asyncio.wait_for(turn, 5.0)
        assert not (tmp_path / "cancel.txt").exists()
        assert rt.approvals.get(pending[0].id).status is ApprovalStatus.CANCELLED
    finally:
        await rt.close()


async def test_awaiting_step_does_not_block_independent_ready_step(tmp_path: Path) -> None:
    rt, _llm = await _runtime(tmp_path, [], permission=PermissionMode.ASK)
    try:
        tasks = rt.unified_tasks
        tasks.create("wait-task", "等待任务", "A/B", actor=TaskActor.USER)
        tasks.set_plan(
            "wait-task",
            [
                PlanStep(id="A", title="需审批", resource="a.txt"),
                PlanStep(id="B", title="独立", resource="b.txt"),
            ],
            mode=PlanMode.DAG,
        )
        tasks.mark_step_awaiting_approval("wait-task", "apr_test", resource="a.txt")
        assert [step.id for step in tasks.ready_steps("wait-task")] == ["B"]
        assert tasks.release_step_approval("apr_test", approved=True) == ("wait-task", "A")
    finally:
        await rt.close()


async def test_approval_step_is_scoped_and_cannot_be_supplied_in_a_plan(tmp_path: Path) -> None:
    rt, _ = await _runtime(tmp_path, [], permission=PermissionMode.ASK)
    try:
        tasks = rt.unified_tasks
        for tid in ("wrong", "right"):
            tasks.create(tid, tid, tid, actor=TaskActor.USER)
            step = PlanStep(id="step", title="A", approval_id="apr_foreign")
            assert tasks.set_plan(tid, [step]).plan.steps[0].approval_id is None
            assert tasks.replan(tid, [step]).plan.steps[0].approval_id is None
            assert tasks.mark_step_awaiting_approval(tid, "same") == "step"
        assert tasks.release_step_approval("same", approved=True) is None
        assert tasks.release_step_approval("same", task_id="right", approved=False) == (
            "right",
            "step",
        )
        assert tasks.get("wrong").plan.steps[0].approval_id == "same"
        assert tasks.release_step_approval("same", task_id="right", approved=True) is None
        assert tasks.get("right").plan.steps[0].status == "pending"
    finally:
        await rt.close()


def _step_case(tmp_path: Path, clock: FrozenClock) -> tuple[UnifiedTaskService, ApprovalRequest]:
    tasks = UnifiedTaskService(tmp_path / "tasks.json", clock=clock)
    tasks.create("t1", "审批任务", "写文件", actor=TaskActor.USER)
    tasks.set_plan("t1", [PlanStep(id="a", title="文件", resource="a.txt")], mode=PlanMode.DIRECT)
    request = _request("write_file", {"path": "a.txt"}, DangerLevel.WRITE)
    return tasks, request.model_copy(update={"task_id": "t1"})


@pytest.mark.parametrize("existing", [True, False])
async def test_attach_failure_rolls_back_step_and_invalidates_only_new_approval(
    tmp_path: Path,
    existing: bool,
) -> None:
    clock = FrozenClock(START)
    tasks, request = _step_case(tmp_path, clock)
    svc = _service(tmp_path, clock)
    resumes = []
    broker = UnifiedApprovalBroker(svc, tasks=tasks, on_resume_needed=resumes.append)
    task = tasks.get("t1")
    before = task.model_copy(deep=True)
    disk = await asyncio.to_thread(tasks.path.read_bytes)
    if existing:
        await svc.request_approval(
            request,
            task_id="t1",
            version=task.revision,
            expires_at=svc.approval_expiry(),
            rule_version=svc.rule_version,
        )
    with (
        patch.object(tasks, "_save", side_effect=OSError("cannot attach")),
        pytest.raises(OSError, match="cannot attach"),
    ):
        await broker.approve(request)
    assert tasks.get("t1") is task and task == before
    assert await asyncio.to_thread(tasks.path.read_bytes) == disk
    [saved] = _service(tmp_path, clock).snapshot()["approvals"]
    assert saved["status"] == ("pending" if existing else "cancelled")
    if not existing:
        assert not await broker.resolve(saved["id"], approved=True, actor="user")
        assert svc.tool_execution_block_reason(request.session_id) is None
    assert (
        not broker._waiting and not svc.list_tokens() and not svc.pending_resumes() and not resumes
    )


@pytest.mark.parametrize("detached", [False, True])
async def test_release_failure_cannot_start_or_schedule_an_approved_tool(
    tmp_path: Path,
    detached: bool,
) -> None:
    clock = FrozenClock(START)
    tasks, request = _step_case(tmp_path, clock)
    svc = _service(tmp_path, clock)
    resumes = []
    broker = UnifiedApprovalBroker(svc, tasks=tasks, on_resume_needed=resumes.append)
    waiting = asyncio.create_task(broker.approve(request))
    try:
        [record] = await broker.wait_for_pending()
        task = tasks.get("t1")
        assert task.plan.steps[0].approval_id == record.id and task.revision > record.version
        duplicate = await asyncio.wait_for(broker.approve(request), 1)
        assert not duplicate.approved and broker.pending() == [record] and not waiting.done()
        before = task.model_copy(deep=True)
        disk = await asyncio.to_thread(tasks.path.read_bytes)
        if detached:
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        with (
            patch.object(tasks, "_save", side_effect=OSError("cannot release")),
            pytest.raises(OSError, match="cannot release"),
        ):
            await broker.resolve(record.id, approved=True, actor="user")
        if not detached:
            outcome = await asyncio.wait_for(waiting, 1)
            assert not outcome.approved and outcome.blocked_by == "unconfirmed"
            assert "approved" in outcome.note and "not executed" in outcome.note
        assert tasks.get("t1") is task and task == before
        assert await asyncio.to_thread(tasks.path.read_bytes) == disk
        assert not await broker.resolve(record.id, approved=True, actor="user")
        restarted = _service(tmp_path, clock)
        assert restarted.get_approval(record.id).status is ApprovalStatus.APPROVED
        assert len(restarted.list_tokens()) == (0 if detached else 1)
        assert all(token.consumed for token in restarted.list_tokens())
        assert not broker._waiting and not restarted.pending_resumes() and not resumes
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


async def test_cancelled_wait_keeps_original_expiry_and_releases_without_a_post(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(START)
    tasks, request = _step_case(tmp_path, clock)
    # 冻结墙钟：短 TTL 在挂步成功后换算为原始单调截止，不靠修改已注册的等待者。
    svc = AuthorizationService(tmp_path / ".ua" / "authorization.json", clock, approval_ttl_s=0.5)
    resumes = []
    broker = UnifiedApprovalBroker(svc, tasks=tasks, on_resume_needed=resumes.append)
    waiting = asyncio.create_task(broker.approve(request))
    [record] = await broker.wait_for_pending()
    task = tasks.get("t1")
    assert task.plan.steps[0].approval_id == record.id
    released = asyncio.Event()
    release = tasks.release_step_approval

    def observe(*args: Any, **kwargs: Any) -> Any:
        result = release(*args, **kwargs)
        released.set()
        return result

    with patch.object(tasks, "release_step_approval", side_effect=observe):
        deadline = broker._waiting[record.id].deadline
        assert record.expires_at == START + timedelta(seconds=0.5)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert not broker._waiting and broker.pending() == [record]
        assert broker._detached[record.id].when() == deadline
        duplicate = await asyncio.wait_for(broker.approve(request), 1)
        assert not duplicate.approved and duplicate.blocked_by == "unconfirmed"
        assert broker.pending() == [record] and task.plan.steps[0].approval_id == record.id
        await asyncio.wait_for(released.wait(), 2)
    assert task.plan.steps[0].approval_id is None
    assert (
        task.plan.steps[0].status == "pending"
        and task.plan.steps[0].failure == "approval timed out"
    )
    assert sum(row.action == "release_approval" for row in task.history) == 1
    restarted = _service(tmp_path, clock)
    assert restarted.get_approval(record.id).status is ApprovalStatus.EXPIRED
    assert (
        not broker._detached
        and not resumes
        and not restarted.list_tokens()
        and not restarted.pending_resumes()
    )


async def test_same_operation_from_different_members_has_independent_waiters(
    tmp_path: Path,
) -> None:
    svc = _service(tmp_path, FrozenClock(START))
    both = asyncio.Event()

    async def notify(_record: Any, kind: str) -> None:
        if kind == "requested" and len(svc.pending_approvals()) == 2:
            both.set()

    broker = UnifiedApprovalBroker(svc, on_approval_event=notify)
    request = _request("write_file", {"path": "same"}, DangerLevel.WRITE)
    waiting = [
        asyncio.create_task(
            broker.approve(request.model_copy(update={"source_session_id": member}))
        )
        for member in ("member-a", "member-b")
    ]
    try:
        await asyncio.wait_for(both.wait(), 2)
        by_member = {row.source_session_id: row for row in broker.pending()}
        assert set(by_member) == {"member-a", "member-b"}
        assert await broker.resolve(by_member["member-a"].id, approved=False, actor="user")
        assert not (await asyncio.wait_for(waiting[0], 1)).approved
        assert not waiting[1].done() and broker.pending() == [by_member["member-b"]]
        assert await broker.resolve(by_member["member-b"].id, approved=True, actor="user")
        assert (await asyncio.wait_for(waiting[1], 1)).approved
        [token] = svc.list_tokens()
        assert token.consumed and token.approval_id == by_member["member-b"].id
    finally:
        for job in waiting:
            job.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)


async def test_monotonic_cutoff_wins_before_timeout_waiter_can_resume(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    tasks, request = _step_case(tmp_path, clock)
    svc = _service(tmp_path, clock)
    broker = UnifiedApprovalBroker(svc, tasks=tasks)
    waiting = asyncio.create_task(broker.approve(request))
    try:
        [record] = await broker.wait_for_pending()
        # 只令单调截止到达，冻结墙钟，不向等待者让出调度机会。
        broker._waiting[record.id].deadline = asyncio.get_running_loop().time() - 1
        assert not await broker.resolve(
            record.id, approved=True, actor="user", version=record.version
        )
        assert (await asyncio.wait_for(waiting, 1)).blocked_by == "expired"
        assert _service(tmp_path, clock).get_approval(record.id).status is ApprovalStatus.EXPIRED
        assert sum(row.action == "release_approval" for row in tasks.get("t1").history) == 1
        assert not svc.list_tokens() and not svc.pending_resumes()
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


@pytest.mark.parametrize("expire", [True, False])
async def test_real_executor_distinguishes_broker_timeout_from_user_rejection(
    tmp_path: Path, expire: bool
) -> None:
    rt, _ = await _runtime(
        tmp_path,
        [
            tool_stream([("c1", "write_file", {"path": "refused.txt", "content": "NO"})]),
            text_stream("结束"),
        ],
        permission=PermissionMode.ASK,
    )
    try:
        log = await rt.new_session(title="审批退出原因")
        agent = rt.agent(log, approver=rt.approvals, bus=TypedEventBus())
        agent.send("写文件")
        turn = asyncio.create_task(agent.run_turn())
        [record] = await rt.approvals.wait_for_pending()
        if expire:
            rt.approvals._waiting[record.id].deadline = asyncio.get_running_loop().time() - 1
        assert await rt.approvals.resolve(record.id, approved=False, actor="user") is not expire
        await asyncio.wait_for(turn, 5)
        [result] = [event.data for event in log.events if event.type == "tool/result"]
        [decision] = [event.data for event in log.events if event.type == "approval/decided"]
        assert not decision["approved"] and ("timed out" in decision["note"]) is expire
        assert ("user denied" in str(result)) is not expire and (
            "timed out" in str(result)
        ) is expire
        assert not (tmp_path / "refused.txt").exists() and not rt.authorization.list_tokens()
    finally:
        await rt.close()


async def test_expiry_reads_are_pure_and_late_decision_releases_only_its_waiter(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(START)
    service = _service(tmp_path, clock)
    tasks = Mock()
    tasks.get.return_value = None
    resumes = []
    broker = UnifiedApprovalBroker(service, tasks=tasks, on_resume_needed=resumes.append)
    request = _request("write_file", {"path": "never"}, DangerLevel.WRITE).model_copy(
        update={"wait_until": START + timedelta(seconds=3), "task_id": "target"}
    )
    waiting = asyncio.create_task(broker.approve(request))
    try:
        (item,) = await broker.wait_for_pending()
        other = await service.request_approval(_request("shell", {}, DangerLevel.EXEC))
        clock.advance(3)
        with patch.object(service, "_save", wraps=service._save) as save:
            assert broker.pending() == [other]
            expired = broker.get(item.id)
            assert expired.status is ApprovalStatus.EXPIRED and expired.resolved_at is None
            assert broker.product_payload(expired)["timeout_at"] == clock.now().isoformat()
            assert not waiting.done() and not resumes
            save.assert_not_called()
            assert not await broker.resolve(
                item.id, approved=True, actor="user", version=item.version
            )
            assert not await broker.resolve(item.id, approved=False, actor="user")
            save.assert_called_once()
        outcome = await asyncio.wait_for(waiting, 1)
        assert not outcome.approved and "timed out" in outcome.note
        tasks.release_step_approval.assert_called_once_with(
            item.id, task_id="target", approved=False, reason="approval timed out"
        )
        assert not service.list_tokens() and not resumes
        restarted = _service(tmp_path, clock)
        assert restarted.get_approval(item.id).resolved_at == clock.now()
        assert restarted.pending_approvals() == [other]
        assert [
            a["kind"] for a in restarted.snapshot()["audit"] if a["approval_id"] == item.id
        ] == ["approval_requested", "approval_expired"]
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


async def test_broker_monotonic_timeout_persists_without_wall_clock_advance(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock)
    broker = UnifiedApprovalBroker(svc)
    request = _request("shell", {}, DangerLevel.EXEC).model_copy(
        update={
            "wait_until": START + timedelta(seconds=5),
            "wait_deadline": asyncio.get_running_loop().time() + 0.01,
        }
    )
    result = await asyncio.wait_for(broker.approve(request), 1)
    assert not result.approved and not broker.pending() and not broker._waiting
    [saved] = _service(tmp_path, clock).snapshot()["approvals"]
    assert saved["status"] == "expired" and saved["resolved_at"]
    assert not await broker.resolve(saved["id"], approved=True, actor="user")
    assert not svc.list_tokens() and not svc.pending_resumes()


def test_authz_management_api_exposes_grants_and_emergency(tmp_path: Path) -> None:
    import asyncio

    from fastapi.testclient import TestClient

    from universal_agent.interfaces.api.app import create_app

    settings = Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=tmp_path / ".ua",
        skills_dir=tmp_path / ".ua" / "skills",
        memory_file=tmp_path / ".ua" / "memory.jsonl",
        permission=PermissionMode.ASK,
        task_driver=False,
    )

    async def build():
        registry = LlmRegistry()
        registry.register(FakeLlm([text_stream("hi")]), name="fake", make_default=SELECTION)
        return await Runtime.create(settings, llm=registry, clock=FrozenClock(START))

    runtime = asyncio.run(build())
    app = create_app(settings, runtime=runtime)
    token = app.state.admin_token
    assert token, "管理凭据必须由装配注入"
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        # FIX-02：无凭据/错误凭据必须 403，认证失败不得静默降级。
        assert client.post("/authz/emergency-stop").status_code == 403
        assert (
            client.post(
                "/authz/emergency-stop", headers={"x-ua-control-token": "wrong"}
            ).status_code
            == 403
        )
        assert client.get("/authz").status_code == 403
        headers = {"x-ua-control-token": token}
        created = client.post(
            "/authz/grants",
            json={"id": "api-g", "scope": "task", "tools": ["write_file"], "max_risk": "R2"},
            headers=headers,
        )
        assert created.status_code == 200, created.text
        assert client.get("/authz/grants", headers=headers).json()[0]["id"] == "api-g"
        assert client.post("/authz/emergency-stop", headers=headers).json() == {"emergency": True}
        assert client.get("/authz", headers=headers).json()["emergency"] is True
        assert client.post("/authz/emergency-resume", headers=headers).json() == {
            "emergency": False
        }
    # 非回环请求即使带正确凭据也应被拒（回环是独立的一层）。
    with TestClient(app, client=("8.8.8.8", 50000)) as client:
        assert (
            client.post("/authz/emergency-stop", headers={"x-ua-control-token": token}).status_code
            == 403
        )


async def test_global_allow_cannot_override_local_grant_boundary(tmp_path: Path) -> None:
    """FIX-01：全局 ALLOW 下，局部授权的资源/范围限制必须生效，且取所有适用授权的交集。"""
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock, mode=PermissionMode.ALLOW)
    await svc.create_grant(
        "g-scope",
        scope=GrantScope.LIMITED,
        tools=("write_file",),
        resources=("allowed.txt",),
        max_risk=RiskLevel.R2,
    )
    # 目录内：有效授权放行
    inside = await svc.decide(
        "write_file", {"path": "allowed.txt", "content": "x"}, DangerLevel.WRITE, session_id="s"
    )
    assert inside.kind is DecisionKind.ALLOW and inside.grant_id == "g-scope"
    # 目录外：被局部边界拦下，不得回退 base ALLOW（CHECK-02 原 FAIL 点）
    outside = await svc.decide(
        "write_file", {"path": "other.txt", "content": "x"}, DangerLevel.WRITE, session_id="s"
    )
    assert outside.kind is DecisionKind.ASK and outside.rule == "authorization-boundary"


async def test_grant_invalid_states_cannot_fallback_to_base_allow(tmp_path: Path) -> None:
    """FIX-01：过期 / 耗尽 / 撤销 / task 不匹配的授权不得经 base ALLOW 恢复权限。"""
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock, mode=PermissionMode.ALLOW)
    await svc.create_grant(
        "g-exhaust",
        scope=GrantScope.LIMITED,
        task_id="t1",
        tools=("write_file",),
        resources=("a.txt",),
        max_risk=RiskLevel.R2,
        max_uses=1,
    )
    args = {"path": "a.txt", "content": "x"}
    first = await svc.decide("write_file", args, DangerLevel.WRITE, session_id="s", task_id="t1")
    assert first.kind is DecisionKind.ALLOW
    # 耗尽后：base ALLOW 不得救回
    exhausted = await svc.decide(
        "write_file", args, DangerLevel.WRITE, session_id="s", task_id="t1"
    )
    assert exhausted.kind is DecisionKind.ASK and exhausted.rule == "authorization-boundary"
    # 撤销后
    await svc.set_grant_status("g-exhaust", GrantStatus.REVOKED, actor="user")
    revoked = await svc.decide("write_file", args, DangerLevel.WRITE, session_id="s", task_id="t1")
    assert revoked.kind is DecisionKind.ASK and revoked.rule == "authorization-boundary"
    # task 不匹配：针对 t1 的授权不管辖无关任务 t2，不得意外限制它（保持 base ALLOW）。
    cross = await svc.decide("write_file", args, DangerLevel.WRITE, session_id="s", task_id="t2")
    assert cross.kind is DecisionKind.ALLOW


async def test_background_and_plugin_cannot_expand_past_boundary(tmp_path: Path) -> None:
    """FIX-01：后台主体与插件声明都不得借全局 ALLOW 越过局部授权边界。"""
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock, mode=PermissionMode.ALLOW)
    await svc.create_grant(
        "g-bg",
        scope=GrantScope.LIMITED,
        subject="background",
        tools=("write_file",),
        resources=("allowed.txt",),
        max_risk=RiskLevel.R2,
    )
    # 后台主体 + 目录外：边界拦截
    bg_out = await svc.decide(
        "write_file",
        {"path": "other.txt"},
        DangerLevel.WRITE,
        session_id="bg",
        subject="background",
    )
    assert bg_out.kind is DecisionKind.ASK and bg_out.rule == "authorization-boundary"
    # 插件声明只记审计，不授予权限：全局 ALLOW 下无管辖记录时保留既有行为，
    # 但插件主体（无显式授权）不得获得超出 base 的权限。
    svc.register_plugin_claim("mcp-demo", {"tools": ["write_file"]}, actor="user")
    assert svc.list_grants() == [svc.get_grant("g-bg")]


async def test_multiple_grants_intersection_not_union(tmp_path: Path) -> None:
    """FIX-01：多条授权取交集，不能拼接出单条不具备的权限。"""
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock, mode=PermissionMode.ALLOW)
    await svc.create_grant(
        "g-tool", scope=GrantScope.LIMITED, tools=("write_file",), max_risk=RiskLevel.R4
    )
    # 第二条只授权 R0 风险：交集把 write_file(R2) 限制到 R0，因此应转审批。
    await svc.create_grant(
        "g-cap", scope=GrantScope.LIMITED, tools=("write_file",), max_risk=RiskLevel.R0
    )
    decision = await svc.decide(
        "write_file", {"path": "a.txt", "content": "x"}, DangerLevel.WRITE, session_id="s"
    )
    assert decision.kind is DecisionKind.ASK, "交集风险上限应阻止放宽后的放行"


async def test_real_executor_global_allow_boundary_has_no_side_effect(tmp_path: Path) -> None:
    """FIX-01：真实 Agent Loop + ToolExecutor，全局 ALLOW 下越界写入不得触发 handler。"""
    for case_name, granted_path, attempted_path in (
        ("outside", "allowed.txt", "outside.txt"),
        ("inside", "allowed.txt", "allowed.txt"),
    ):
        case = tmp_path / case_name
        case.mkdir()
        script = [
            tool_stream([("c1", "write_file", {"path": attempted_path, "content": "OK"})]),
            text_stream("完成"),
        ]
        rt, _llm = await _runtime(case, script, permission=PermissionMode.ALLOW)
        try:
            await rt.authorization.create_grant(
                "g-real",
                scope=GrantScope.LIMITED,
                tools=("write_file",),
                resources=(granted_path,),
                max_risk=RiskLevel.R2,
            )
            log = await rt.new_session(title="boundary")
            agent = rt.agent(log, approver=rt.approvals, bus=TypedEventBus())
            agent.send("写文件")
            turn = asyncio.create_task(agent.run_turn())
            if attempted_path != granted_path:
                pending = await rt.approvals.wait_for_pending()
                assert pending and pending[0].tool == "write_file"
                # 拒绝越界操作：handler 不得执行、无副作用
                assert await rt.approvals.resolve(pending[0].id, approved=False, actor="user")
                await asyncio.wait_for(turn, 5.0)
                assert not (case / attempted_path).exists()
            else:
                result = await asyncio.wait_for(turn, 5.0)
                assert result is not None
                assert (case / granted_path).read_text(encoding="utf-8") == "OK"
        finally:
            await rt.close()


async def test_resume_reuses_approval_only_for_identical_operation(tmp_path: Path) -> None:
    """FIX-03：批准凭据只被相同 fingerprint 的重放消费一次；参数变化必须重新审批。"""
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock)
    request = _request("write_file", {"path": "resume.txt", "content": "OK"}, DangerLevel.WRITE)
    record = await svc.request_approval(request, task_id="t", risk=RiskLevel.R2)
    await svc.resolve_approval(record.id, approved=True, actor="user")

    digest = svc.fingerprint(request, task_id="t", risk=RiskLevel.R2)
    assert await svc.consume_approval_by_fingerprint(digest) is True
    assert await svc.consume_approval_by_fingerprint(digest) is False, "一次性凭据不得重复消费"
    changed = _request(
        "write_file", {"path": "resume.txt", "content": "CHANGED"}, DangerLevel.WRITE
    )
    assert (
        await svc.consume_approval_by_fingerprint(
            svc.fingerprint(changed, task_id="t", risk=RiskLevel.R2)
        )
        is False
    ), "参数变化不得复用旧批准"


async def test_resume_intent_blocked_on_cancel_or_emergency(tmp_path: Path) -> None:
    """FIX-03：取消/过期/紧急停止后，待恢复意图不得产生可执行凭据。"""
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock)
    request = _request("write_file", {"path": "x.txt", "content": "x"}, DangerLevel.WRITE)
    record = await svc.request_approval(request, task_id="t", risk=RiskLevel.R2)
    await svc.resolve_approval(record.id, approved=True, actor="user")
    digest = svc.fingerprint(request, task_id="t", risk=RiskLevel.R2)
    assert len(svc.pending_resumes()) == 1

    # 取消任务：审批置 CANCELLED，凭据不再有效，待恢复意图消失。
    await svc.cancel_approvals_for_task("t", actor="user")
    assert svc.pending_resumes() == []
    assert await svc.consume_approval_by_fingerprint(digest) is False

    # 紧急停止后即使仍有已批准凭据，也不得恢复执行。
    svc2 = _service(tmp_path / "e", clock)
    rec2 = await svc2.request_approval(request, task_id="t2", risk=RiskLevel.R2)
    await svc2.resolve_approval(rec2.id, approved=True, actor="user")
    await svc2.emergency_stop(actor="user")
    intent_id = svc2.pending_resumes()[0].id
    await svc2.mark_resume(intent_id, ResumeStatus.BLOCKED, reason="emergency stop")
    assert svc2.get_resume(intent_id).status is ResumeStatus.BLOCKED
    assert svc2.pending_resumes() == []


async def test_fingerprint_binds_sensitive_argument_values(tmp_path: Path) -> None:
    """P1-6：审批指纹必须绑定敏感实参本身。

    脱敏只用于展示/审计；若用它算指纹，token=A 与 token=B 会得到同一指纹，
    一次批准就能放行不同密钥/收款参数的操作。
    """
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock)
    a = _request("http_request", {"url": "https://api.example", "token": "KEY_A"}, DangerLevel.EXEC)
    b = _request("http_request", {"url": "https://api.example", "token": "KEY_B"}, DangerLevel.EXEC)
    fa = svc.fingerprint(a, task_id="t", risk=RiskLevel.R2)
    fb = svc.fingerprint(b, task_id="t", risk=RiskLevel.R2)
    assert fa != fb, "敏感值变化必须改变指纹，否则一次批准会放行不同密钥"

    # 展示层仍脱敏：审批条目里看不到明文密钥。
    shown = svc.redact_arguments(a.arguments)
    assert shown["token"] == "***" and shown["url"] == "https://api.example"


async def test_resolve_approval_cas_rejects_stale_version(tmp_path: Path) -> None:
    """P1-8：审批版本（任务 revision）变化时旧版本批准必须失败。"""
    clock = FrozenClock(START)
    svc = _service(tmp_path, clock)
    record = await svc.request_approval(
        _request("write_file", {"path": "x.txt"}, DangerLevel.WRITE),
        task_id="t",
        risk=RiskLevel.R2,
        version=1,
    )
    # 用过期版本解析：CAS 拒绝，返回 None，审批仍是 PENDING。
    stale = await svc.resolve_approval(record.id, approved=True, actor="user", version=99)
    assert stale is None
    assert svc.get_approval(record.id).status is ApprovalStatus.PENDING
    # 正确版本可批准。
    ok = await svc.resolve_approval(record.id, approved=True, actor="user", version=1)
    assert ok is not None and svc.get_approval(record.id).status is ApprovalStatus.APPROVED


def test_resume_execution_evidence_requires_real_successful_tool_result() -> None:
    """审批恢复：凭据消费不能单独作为 EXECUTED 依据（必须有本轮成功 tool/result）。"""
    from types import SimpleNamespace

    from universal_agent.interfaces.api.app import resume_execution_evidence
    from universal_agent.kernel.execution import ToolExecution
    from universal_agent.session.events import SessionEventType

    def event(
        seq: int, *, call_id: str, error: bool, execution: str | None, code: str | None = None
    ):
        data: dict[str, Any] = {
            "message": {"tool_call_id": call_id, "is_error": error},
            "execution": execution,
        }
        if code is not None:
            data["code"] = code
        return SimpleNamespace(type=SessionEventType.TOOL_RESULT, seq=seq, data=data)

    ev = [
        event(10, call_id="old", error=False, execution=ToolExecution.EXECUTED.value),
        event(11, call_id="c1", error=True, execution=ToolExecution.EXECUTED.value),
        event(12, call_id="c1", error=False, execution=ToolExecution.PARTIAL.value),
        event(13, call_id="c1", error=False, execution=None),
        event(
            14,
            call_id="c1",
            error=False,
            execution=ToolExecution.EXECUTED.value,
            code="TOOL_FAILED",
        ),
        event(16, call_id="c1", error=False, execution=ToolExecution.NOT_EXECUTED.value),
        event(17, call_id="c1", error=False, execution=ToolExecution.UNKNOWN.value),
        event(18, call_id="other", error=False, execution=ToolExecution.EXECUTED.value),
    ]
    # 旧调用成功 / 本轮失败 / 部分执行 / 无执行阶段 / 带错误码：都不算成功证据。
    assert resume_execution_evidence(ev, since_seq=10, tool_call_id="c1") is None
    # 只有"本轮、同一调用、非错误、执行完成、无失败码"才算。
    ev.append(event(15, call_id="c1", error=False, execution=ToolExecution.EXECUTED.value))
    assert "seq=15" in (resume_execution_evidence(ev, since_seq=10, tool_call_id="c1") or "")
    # 没有 tool_call_id 的意图无法核验，保守不执行。
    assert resume_execution_evidence(ev, since_seq=10, tool_call_id=None) is None


@pytest.mark.parametrize("approved", [False, True])
async def test_approval_decision_during_requested_notification_is_not_lost(
    tmp_path: Path, approved: bool
) -> None:
    svc = _service(tmp_path, FrozenClock(START))
    visible = asyncio.Event()
    release_notice = asyncio.Event()

    async def notification(record: Any, kind: str) -> None:
        if kind == "requested":
            visible.set()
            await release_notice.wait()

    broker = UnifiedApprovalBroker(svc, on_approval_event=notification)
    request = _request("write_file", {"path": "never-written.txt"}, DangerLevel.WRITE)
    waiter = asyncio.create_task(broker.approve(request))
    try:
        await asyncio.wait_for(visible.wait(), 1)
        pending = svc.pending_approvals()
        assert len(pending) == 1
        assert await broker.resolve(pending[0].id, approved=approved, actor="user")
        release_notice.set()
        outcome = await asyncio.wait_for(waiter, 1)
        assert outcome.approved is approved
        assert svc.get_approval(pending[0].id).status is (
            ApprovalStatus.APPROVED if approved else ApprovalStatus.REJECTED
        )
        assert len(svc.list_tokens()) == int(approved)
        assert not broker._waiting
        assert not broker._pending_event.is_set()
        assert not (tmp_path / "never-written.txt").exists()
    finally:
        release_notice.set()
        if not waiter.done():
            waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


async def test_driver_waiter_is_not_an_approval_for_the_entire_session(tmp_path: Path) -> None:
    svc = _service(tmp_path, FrozenClock(START))
    requested = asyncio.Event()

    async def visible(_record: Any, kind: str) -> None:
        if kind == "requested":
            requested.set()

    broker = UnifiedApprovalBroker(svc, on_approval_event=visible)
    front = _request("write_file", {"path": "front.txt"}, DangerLevel.WRITE)
    back = _request("write_file", {"path": "back.txt"}, DangerLevel.WRITE)
    assert front.tool_call_id == back.tool_call_id
    waiting = [asyncio.create_task(broker.approve(front))]
    try:
        await asyncio.wait_for(requested.wait(), 2)
        original = broker.pending()[0]
        requested.clear()
        with broker.driver_round(front.session_id):
            duplicate = await asyncio.wait_for(broker.approve(front), 2)
            assert not duplicate.approved and not waiting[0].done()
            waiting.append(asyncio.create_task(broker.approve(back)))
            await asyncio.wait_for(requested.wait(), 2)
            current = next(item for item in broker.pending() if item.id != original.id)
            stop = CancelToken(cause=CancelCause.USER)
            assert broker.stop_driver_waiters(front.session_id, stop) == (current.id,)
            assert await broker.resolve(current.id, approved=False, actor="user")
            assert not (await asyncio.wait_for(waiting[1], 2)).approved
            with pytest.raises(Cancelled) as interrupted:
                await broker.approve(back)
            assert interrupted.value.token is stop
            assert broker.pending() == [original] and not waiting[0].done()
        assert broker.stop_driver_waiters(front.session_id, stop) == ()
        assert await broker.resolve(original.id, approved=True, actor="user")
        assert (await asyncio.wait_for(waiting[0], 2)).approved
    finally:
        for task in waiting:
            task.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)


@pytest.mark.parametrize("expired", [True, False])
async def test_stop_interrupts_requested_notification_without_inventing_decision(
    tmp_path: Path, expired: bool
) -> None:
    clock = FrozenClock(START)
    service = _service(tmp_path, clock)
    started, closed = asyncio.Event(), asyncio.Event()

    async def notify(_record: Any, kind: str) -> None:
        if kind == "requested":
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

    broker = UnifiedApprovalBroker(service, on_approval_event=notify)
    request = _request("write_file", {"path": "absent"}, DangerLevel.WRITE)
    token = CancelToken(cause=CancelCause.USER)
    with broker.driver_round(request.session_id):
        waiter = asyncio.create_task(broker.approve(request))
        try:
            await asyncio.wait_for(started.wait(), 2)
            record = broker.pending()[0]
            if expired:
                clock.advance(3601)
            assert broker.stop_driver_waiters(request.session_id, token) == (record.id,)
            if expired:
                assert not await broker.resolve(record.id, approved=False, actor="user")
            with pytest.raises(Cancelled) as stopped:
                await asyncio.wait_for(waiter, 2)
            assert stopped.value.token is token and closed.is_set()
            assert not broker._waiting
            assert broker.get(record.id).status is (
                ApprovalStatus.EXPIRED if expired else ApprovalStatus.PENDING
            )
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.parametrize("committed", [False, True])
async def test_stopped_waiter_uses_only_committed_decision(tmp_path: Path, committed: bool) -> None:
    clock = FrozenClock(START)
    service = _service(tmp_path, clock)
    tasks = Mock()
    tasks.get.return_value = None
    tasks.release_step_approval.side_effect = OSError("release failed")
    broker = UnifiedApprovalBroker(service, tasks=tasks)
    request = _request("write_file", {"path": "absent"}, DangerLevel.WRITE).model_copy(
        update={"task_id": "t1"}
    )
    token = CancelToken(cause=CancelCause.USER)
    with broker.driver_round(request.session_id):
        waiting = asyncio.create_task(broker.approve(request))
        try:
            record = (await broker.wait_for_pending())[0]
            assert broker.stop_driver_waiters(request.session_id, token) == (record.id,)
            # 不让出事件循环：先完成保存（或抛错），再允许已收到停止的等待者恢复。
            with patch.object(service, "_save", wraps=service._save) as save:
                if not committed:
                    save.side_effect = OSError("decision failed")
                with pytest.raises(
                    OSError, match="release failed" if committed else "decision failed"
                ):
                    await broker.resolve(record.id, approved=committed, actor="user")
            assert not broker._waiting[record.id].ready.done()
            if committed:
                assert (await asyncio.wait_for(waiting, 2)).approved
                tasks.release_step_approval.assert_called_once()
            else:
                with pytest.raises(Cancelled) as exc:
                    await asyncio.wait_for(waiting, 2)
                assert exc.value.token is token
                tasks.release_step_approval.assert_not_called()
            assert _service(tmp_path, clock).get_approval(record.id).status is (
                ApprovalStatus.APPROVED if committed else ApprovalStatus.PENDING
            )
            assert not broker._waiting
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)


async def test_approval_winner_is_not_reversed_by_stop_during_decided_notice(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path, FrozenClock(START))
    visible, release = asyncio.Event(), asyncio.Event()
    resumes = []

    async def notify(_record: Any, kind: str) -> None:
        if kind == "approved":
            visible.set()
            await release.wait()

    broker = UnifiedApprovalBroker(
        service, on_approval_event=notify, on_resume_needed=resumes.append
    )
    request = _request("write_file", {"path": "absent"}, DangerLevel.WRITE)
    with broker.driver_round(request.session_id):
        waiter = asyncio.create_task(broker.approve(request))
        record = (await broker.wait_for_pending())[0]
        decision = asyncio.create_task(broker.resolve(record.id, approved=True, actor="user"))
        try:
            await asyncio.wait_for(visible.wait(), 2)
            broker.stop_driver_waiters(request.session_id, CancelToken(cause=CancelCause.USER))
            assert not await broker.resolve(record.id, approved=False, actor="user")
            assert (await asyncio.wait_for(waiter, 2)).approved
            assert broker.get(record.id).status is ApprovalStatus.APPROVED and resumes == []
        finally:
            release.set()
            waiter.cancel()
            await asyncio.gather(waiter, decision, return_exceptions=True)
        assert decision.result() and not resumes


@pytest.mark.parametrize("first", [False, True])
async def test_concurrent_decisions_only_wake_the_winning_outcome(
    tmp_path: Path, first: bool
) -> None:
    svc = _service(tmp_path, FrozenClock(START))
    notices = []

    async def note(_record: Any, kind: str) -> None:
        notices.append(kind)

    broker = UnifiedApprovalBroker(svc, on_approval_event=note)
    waiter = asyncio.create_task(
        broker.approve(_request("write_file", {"path": "x"}, DangerLevel.WRITE))
    )
    ready = asyncio.Event()
    decisions = []
    try:
        record = (await broker.wait_for_pending())[0]

        async def decide(approved: bool) -> bool:
            ready.set()
            return await broker.resolve(record.id, approved=approved, actor="user")

        async with svc._lock:
            for value in (first, not first, first):
                ready.clear()
                decisions.append(asyncio.create_task(decide(value)))
                await asyncio.wait_for(ready.wait(), 2)
        assert await asyncio.gather(*decisions) == [True, False, False]
        assert (await asyncio.wait_for(waiter, 2)).approved is first
        assert notices == ["requested", "approved" if first else "rejected"]
        assert len(svc.list_tokens()) == int(first)
    finally:
        for task in [waiter, *decisions]:
            task.cancel()
        await asyncio.gather(waiter, *decisions, return_exceptions=True)


async def test_cancel_during_requested_notification_cleans_approval_waiter(tmp_path: Path) -> None:
    svc = _service(tmp_path, FrozenClock(START))
    visible = asyncio.Event()

    async def notification(record: Any, kind: str) -> None:
        if kind == "requested":
            visible.set()
            await asyncio.Event().wait()

    broker = UnifiedApprovalBroker(svc, on_approval_event=notification)
    waiter = asyncio.create_task(
        broker.approve(_request("write_file", {"path": "cancelled.txt"}, DangerLevel.WRITE))
    )
    try:
        await asyncio.wait_for(visible.wait(), 1)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not broker._waiting
        assert not broker._pending_event.is_set()
        assert svc.pending_approvals()[0].status is ApprovalStatus.PENDING
        assert svc.list_tokens() == []
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.parametrize("scenario", ["last_live", "rebound", "detached_exhausted"])
async def test_round_approval_requires_current_binding_and_only_new_turn_needs_budget(
    tmp_path: Path, scenario: str
) -> None:
    clock = FrozenClock(START)
    tasks = UnifiedTaskService(tmp_path / "tasks.json", clock=clock)
    auth = _service(tmp_path, clock)
    resumes = []
    broker = UnifiedApprovalBroker(auth, tasks=tasks, on_resume_needed=resumes.append)
    request = _request("write_file", {"path": "a.txt"}, DangerLevel.WRITE).model_copy(
        update={"task_id": "a"}
    )
    sid = request.session_id
    task = tasks.create("a", "原任务", "审批", session_id=sid, round_limit=1)
    tasks.set_plan(task.id, [PlanStep(id="f", title="文件", resource="a.txt")])
    if scenario != "rebound":
        assert tasks.record_dispatch(
            task.id, "dispatch_steps", session_id=sid, expected_revision=task.revision, event_seq=0
        )
    waiting = asyncio.create_task(broker.approve(request))
    try:
        [record] = await broker.wait_for_pending()
        if scenario == "last_live":
            assert await broker.resolve(record.id, approved=True, actor="user")
            assert (await waiting).approved and task.round_budget.used == 1
            assert not resumes and not auth.pending_resumes()
            tasks.finish_dispatch(task, uncertain=False)
            assert task.status.value == "paused"
        else:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            if scenario == "rebound":
                tasks.create("b", "另一项", "不能代执行", session_id=sid)
            else:
                tasks.finish_dispatch(task, uncertain=False)
            assert not await broker.resolve(record.id, approved=True, actor="user")
            assert broker.pending() == [record]
            assert not resumes and not auth.list_tokens() and not auth.pending_resumes()
            assert task.plan.steps[0].status == "awaiting_approval"
            if scenario == "rebound":
                assert tasks.dispatch_for_session(sid).id == "b"
                assert task.round_budget.used == tasks.get("b").round_budget.used == 0
            assert await broker.resolve(record.id, approved=False, actor="user")
            assert task.plan.steps[0].status == "pending"
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
