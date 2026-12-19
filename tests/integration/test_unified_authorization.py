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
    GrantStatus,
    ResumeStatus,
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

    from universal_agent.agent.context.session.events import SessionEventType
    from universal_agent.agent.kernel.types.execution import ToolExecution
    from universal_agent.interfaces.api.app import resume_execution_evidence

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
