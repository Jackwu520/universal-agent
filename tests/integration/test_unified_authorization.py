"""TASK-08 统一授权：真实执行链上的确定性验收。

所有副作用限制在 tmp_path；模型用 FakeLlm 脚本，时钟 FrozenClock，审批由
UnifiedApprovalBroker 持久化并显式答复。不 mock 权限判定与工具执行。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.task import PlanMode, PlanStep, TaskActor
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.bootstrap.authorization_wiring import UnifiedApprovalBroker
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.authorization.contracts import (
    ApprovalStatus,
    GrantScope,
    RiskLevel,
)
from universal_agent.security.authorization.service import AuthorizationService
from universal_agent.security.policy.permission import (
    ApprovalRequest,
    DangerLevel,
    DecisionKind,
    PermissionMode,
    Policy,
)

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
    tokens = recovered.list_tokens()
    assert len(tokens) == 1 and await recovered.consume_token(tokens[0].id, record.fingerprint)
    assert not await recovered.consume_token(tokens[0].id, record.fingerprint)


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
            svc_obj.create("auth-task", "审批任务", "写文件", actor=TaskActor.USER)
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
            assert await broker.resolve(pending[0].id, approved=approved, actor="user")
            result = await asyncio.wait_for(turn, 5.0)
            assert result is not None
            assert (case / "out.txt").exists() is approved
            task = svc_obj.get("auth-task")
            assert task is not None
            assert task.plan.steps[0].approval_id is None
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
        tasks.create("cancel-task", "取消任务", "写文件", actor=TaskActor.USER)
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
    with TestClient(create_app(settings, runtime=runtime)) as client:
        created = client.post(
            "/authz/grants",
            json={"id": "api-g", "scope": "task", "tools": ["write_file"], "max_risk": "R2"},
        )
        assert created.status_code == 200, created.text
        assert client.get("/authz/grants").json()[0]["id"] == "api-g"
        assert client.post("/authz/emergency-stop").json() == {"emergency": True}
        assert client.get("/authz").json()["emergency"] is True
        assert client.post("/authz/emergency-resume").json() == {"emergency": False}
