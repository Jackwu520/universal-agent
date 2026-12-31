"""T09B: persisted operation limits and the real unified admission pipeline.

Only deterministic in-process runtimes and synthetic EXEC handlers are used;
no host command, real model, deployment or public listener is started.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from pydantic import BaseModel

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.execution import ToolExecution
from universal_agent.kernel.task import TaskActor, TaskOperationMode, TaskSource
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.model.types import ToolCallBlock
from universal_agent.security.contracts import GrantScope
from universal_agent.security.permission import (
    ApprovalOutcome,
    DangerLevel,
    PermissionMode,
    task_operation_block_reason,
)
from universal_agent.subagent.tools import SubagentRequest
from universal_agent.task.service import TaskManagementError, UnifiedTaskService
from universal_agent.tool.registry import ToolRegistry
from universal_agent.tool.stages import EVENT_TOOL_PRE_EXECUTE
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome
from universal_agent.world.desktop.tools import build_desktop_tools
from universal_agent.world.web.model import WebPage
from universal_agent.world.web.seam import FETCH, WebSeam
from universal_agent.world.web.tools import build_web_tools


@pytest.fixture
async def runtime(tmp_path: Path):
    data = tmp_path / ".ua"
    settings = Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        full_auto_no_ask=False,
        task_driver=False,
        scheduler_poll_s=3600,
        event_poll_s=3600,
    )
    llm = FakeLlm([])
    registry = LlmRegistry()
    registry.register(llm, name="fake", make_default=ModelSelection(provider="fake", model="m"))
    rt = await Runtime.create(settings, llm=registry)
    try:
        yield rt, llm
    finally:
        await rt.close()


def test_mode_defaults_persistence_inheritance_and_corruption(tmp_path: Path):
    path = tmp_path / "tasks.json"
    svc = UnifiedTaskService(path)
    root = svc.create("ro", "只读", "检查")
    assert root.operation_mode is TaskOperationMode.READ_ONLY
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["tasks"][0]["operation_mode"] == "read_only"
    del raw["tasks"][0]["operation_mode"]
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert UnifiedTaskService(path).get("ro").operation_mode is TaskOperationMode.READ_ONLY
    raw["tasks"][0]["operation_mode"] = "allow_everything"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(TaskManagementError, match="cannot load"):
        UnifiedTaskService(path)


@pytest.mark.parametrize("parent_mode", list(TaskOperationMode))
def test_child_modes_can_only_narrow_and_keep_project(tmp_path: Path, parent_mode):
    svc = UnifiedTaskService(tmp_path / "tasks.json")
    svc.create("p", "父", "检查", workspace=str(tmp_path), operation_mode=parent_mode)
    child = svc.create("c", "子", "检查", parent_id="p", source=TaskSource.SUBAGENT)
    assert child.operation_mode is parent_mode
    assert child.links.workspace == str(tmp_path)
    narrower = svc.create("n", "窄", "检查", parent_id="p", operation_mode="read_only")
    assert narrower.operation_mode is TaskOperationMode.READ_ONLY
    with pytest.raises(TaskManagementError, match="workspace"):
        svc.create("escape", "逃逸", "检查", parent_id="p", workspace=str(tmp_path.parent))
    if parent_mode is not TaskOperationMode.CONTROLLED_EXECUTION:
        with pytest.raises(TaskManagementError, match="broaden"):
            svc.create("wide", "宽", "检查", parent_id="p", operation_mode="controlled_execution")
    restored = UnifiedTaskService(svc.path)
    assert restored.get("c").operation_mode is parent_mode
    assert len(restored.operation_scope("c")) == 2
    restored.pause("p", actor=TaskActor.USER)
    with pytest.raises(TaskManagementError, match="inactive"):
        restored.operation_scope("c")


def test_failed_mode_create_rolls_back_without_ghost(tmp_path: Path):
    svc = UnifiedTaskService(tmp_path / "tasks.json")
    parent = svc.create("p", "父", "检查", operation_mode="limited_edit", workspace=str(tmp_path))
    before = parent.model_dump(mode="json")
    with patch.object(svc, "_save", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            svc.create("c", "子", "编辑", parent_id="p", operation_mode="limited_edit")
    assert svc.get("c") is None
    assert parent.model_dump(mode="json") == before
    svc.create("unrelated", "别的任务", "检查")
    restored = UnifiedTaskService(svc.path)
    assert restored.get("c") is None
    assert restored.get("p").model_dump(mode="json") == before
    with pytest.raises(TaskManagementError, match="invalid task operation mode"):
        svc.create("bad", "错误", "检查", operation_mode="allow")


@pytest.mark.parametrize(
    ("mode", "tool", "danger", "allowed"),
    [
        ("read_only", "read_file", DangerLevel.READ, True),
        ("read_only", "write_file", DangerLevel.WRITE, False),
        ("read_only", "task", DangerLevel.EXEC, False),
        ("read_only", "worktree_manage", DangerLevel.DESTRUCTIVE, False),
        ("limited_edit", "write_file", DangerLevel.WRITE, True),
        ("limited_edit", "edit_file", DangerLevel.WRITE, True),
        ("limited_edit", "propose_patch", DangerLevel.WRITE, True),
        ("limited_edit", "task", DangerLevel.EXEC, True),
        ("limited_edit", "shell", DangerLevel.EXEC, False),
        ("limited_edit", "apply_change", DangerLevel.WRITE, False),
        ("limited_edit", "revert_change", DangerLevel.WRITE, False),
        ("controlled_execution", "exec_argv", DangerLevel.EXEC, True),
        ("controlled_execution", "shell", DangerLevel.EXEC, True),
        ("controlled_execution", "delete_path", DangerLevel.DESTRUCTIVE, False),
        ("controlled_execution", "session_send", DangerLevel.WRITE, False),
        ("controlled_execution", "experience_write", DangerLevel.WRITE, False),
        ("controlled_execution", "env_create", DangerLevel.WRITE, False),
    ],
)
def test_operation_set_is_narrow_not_a_system_grant(mode, tool, danger, allowed):
    parsed = TaskOperationMode(mode)
    assert (task_operation_block_reason(parsed, tool, danger, builtin=True) is None) is allowed
    assert task_operation_block_reason(parsed, tool, danger, builtin=False) is not None


async def _bound(rt: Runtime, mode: str = "read_only"):
    log = await rt.new_session(cwd=str(rt.execution.workspace.root))
    task = rt.unified_tasks.create(
        "scoped",
        "范围任务",
        "检查",
        session_id=str(log.session_id),
        workspace=str(rt.execution.workspace.root),
        operation_mode=mode,
    )
    return log, task


def _ctx(log, agent):
    return ToolContext(session_id=str(log.session_id), turn=1, step=1, services=agent._services)


async def test_readonly_blocks_before_hooks_and_no_real_file_side_effect(runtime, tmp_path):
    rt, _ = runtime
    log, _ = await _bound(rt)
    touched = []
    bus = TypedEventBus()

    async def pre(stage):
        touched.append(stage.call.name)
        return stage

    bus.on(EVENT_TOOL_PRE_EXECUTE, pre)
    agent = rt.agent(log, bus=bus)
    result = await agent._executor.run(
        ToolCallBlock(
            id="write", name="write_file", arguments={"path": "out.txt", "content": "bad"}
        ),
        _ctx(log, agent),
    )
    assert result.execution is ToolExecution.NOT_EXECUTED
    assert result.decision.rule == "task-operation-scope"
    assert touched == []
    assert not (tmp_path / "out.txt").exists()
    (tmp_path / "input.txt").write_text("ok", encoding="utf-8")
    read = await agent._executor.run(
        ToolCallBlock(id="read", name="read_file", arguments={"path": "input.txt"}),
        _ctx(log, agent),
    )
    assert not read.outcome.is_error
    assert touched == ["read_file"]


async def test_limited_edit_real_write_and_escape_blocked(runtime, tmp_path):
    rt, _ = runtime
    log, _ = await _bound(rt, "limited_edit")
    agent = rt.agent(log)
    written = await agent._executor.run(
        ToolCallBlock(
            id="write", name="write_file", arguments={"path": "out.txt", "content": "ok"}
        ),
        _ctx(log, agent),
    )
    assert not written.outcome.is_error
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "ok"
    outside = tmp_path.parent / f"{tmp_path.name}-escape.txt"
    blocked = await agent._executor.run(
        ToolCallBlock(
            id="escape", name="write_file", arguments={"path": str(outside), "content": "bad"}
        ),
        _ctx(log, agent),
    )
    assert blocked.execution is ToolExecution.NOT_EXECUTED
    assert not outside.exists()
    assert task_operation_block_reason(
        TaskOperationMode.LIMITED_EDIT, "shell", DangerLevel.EXEC, builtin=True
    )


class _Args(BaseModel):
    action: str = "read"


class _Approver:
    def __init__(self):
        self.requests = []

    async def approve(self, request):
        self.requests.append(request)
        return ApprovalOutcome(approved=True)


def _synthetic_tools(calls: list[str], *, always_confirm=False):
    async def handler(ctx, args):
        calls.append(args.action)
        return ToolOutcome(content="synthetic handler, not a host command")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="exec_argv",
            description="synthetic EXEC probe",
            args_model=_Args,
            handler=handler,
            danger=DangerLevel.EXEC,
            always_confirm=always_confirm,
        )
    )
    registry.register(
        ToolDefinition(
            name="worktree_manage",
            description="synthetic mixed action probe",
            args_model=_Args,
            handler=handler,
            danger=DangerLevel.READ,
            danger_when=lambda args: (
                DangerLevel.READ
                if args.get("action", "read") == "read"
                else DangerLevel.DESTRUCTIVE
            ),
        )
    )
    return registry


@pytest.mark.parametrize("mode", ["read_only", "limited_edit"])
async def test_exec_and_dynamic_destructive_blocked_without_approval(runtime, mode):
    rt, _ = runtime
    log, _ = await _bound(rt, mode)
    calls = []
    approver = _Approver()
    agent = rt.agent(log, tools=_synthetic_tools(calls), approver=approver)
    for tool, arguments in [("exec_argv", {}), ("worktree_manage", {"action": "discard"})]:
        result = await agent._executor.run(
            ToolCallBlock(id=tool, name=tool, arguments=arguments), _ctx(log, agent)
        )
        assert result.execution is ToolExecution.NOT_EXECUTED
    read = await agent._executor.run(
        ToolCallBlock(id="read", name="worktree_manage", arguments={}), _ctx(log, agent)
    )
    assert not read.outcome.is_error
    assert calls == ["read"]
    assert approver.requests == []


@pytest.mark.parametrize("permission", [PermissionMode.READONLY, PermissionMode.DENY])
async def test_controlled_mode_does_not_override_system_ceiling(runtime, permission):
    rt, _ = runtime
    rt.settings = rt.settings.model_copy(update={"permission": permission})
    log, _ = await _bound(rt, "controlled_execution")
    calls = []
    approver = _Approver()
    agent = rt.agent(
        log, tools=_synthetic_tools(calls), approver=approver, permission=PermissionMode.ALLOW
    )
    result = await agent._executor.run(
        ToolCallBlock(id="exec", name="exec_argv", arguments={}), _ctx(log, agent)
    )
    assert result.execution is ToolExecution.NOT_EXECUTED
    assert calls == []
    assert approver.requests == []


async def test_controlled_mode_keeps_forced_approval_and_background_guard(runtime):
    rt, _ = runtime
    log, _ = await _bound(rt, "controlled_execution")
    calls = []
    approver = _Approver()
    agent = rt.agent(log, tools=_synthetic_tools(calls, always_confirm=True), approver=approver)
    result = await agent._executor.run(
        ToolCallBlock(id="exec", name="exec_argv", arguments={}), _ctx(log, agent)
    )
    assert not result.outcome.is_error
    assert calls == ["read"]
    assert len(approver.requests) == 1 and approver.requests[0].must_confirm
    background = rt.agent(log, tools=_synthetic_tools(calls), background=True)
    denied = await background._executor.run(
        ToolCallBlock(id="bg", name="exec_argv", arguments={}), _ctx(log, background)
    )
    assert denied.execution is ToolExecution.NOT_EXECUTED
    assert calls == ["read"]


async def test_final_admission_rechecks_paused_parent_after_lock_wait(runtime, tmp_path):
    rt, _ = runtime
    log, task = await _bound(rt, "limited_edit")
    grant = await rt.authorization.create_grant(
        "late-grant",
        scope=GrantScope.LIMITED,
        task_id=task.id,
        tools=("write_file",),
        resources=("late.txt",),
        max_uses=1,
        mode=PermissionMode.ALLOW,
    )
    agent = rt.agent(log)
    started = asyncio.Event()
    original = rt.authorization.finalize_admission

    async def finalizer(*args, **kwargs):
        started.set()
        return await original(*args, **kwargs)

    await rt.authorization._lock.acquire()
    pending = None
    try:
        with patch.object(rt.authorization, "finalize_admission", finalizer):
            pending = asyncio.create_task(
                agent._executor.run(
                    ToolCallBlock(
                        id="write",
                        name="write_file",
                        arguments={"path": "late.txt", "content": "bad"},
                    ),
                    _ctx(log, agent),
                )
            )
            await asyncio.wait_for(started.wait(), 2)
            rt.unified_tasks.pause(task.id, actor=TaskActor.USER)
            rt.authorization._lock.release()
            result = await asyncio.wait_for(pending, 2)
        assert result.execution is ToolExecution.NOT_EXECUTED
        assert not (tmp_path / "late.txt").exists()
        assert grant.used == 0 and rt.authorization.get_grant(grant.id).used == 0
    finally:
        if rt.authorization._lock.locked():
            rt.authorization._lock.release()
        if pending is not None and not pending.done():
            pending.cancel()


async def test_rebinding_cannot_reuse_old_executor_scope(runtime, tmp_path):
    rt, _ = runtime
    log, task = await _bound(rt, "limited_edit")
    agent = rt.agent(log)
    old_executor = agent._executor
    rt.unified_tasks.cancel(task.id, actor=TaskActor.USER)
    rt.unified_tasks.create(
        "next", "新任务", "只读", session_id=str(log.session_id), workspace=str(tmp_path)
    )
    old = await old_executor.run(
        ToolCallBlock(id="old", name="write_file", arguments={"path": "bad.txt", "content": "bad"}),
        _ctx(log, agent),
    )
    assert old.execution is ToolExecution.NOT_EXECUTED
    rt.rebind_agent(agent, log)
    assert agent._executor is not old_executor
    fresh = await agent._executor.run(
        ToolCallBlock(id="new", name="write_file", arguments={"path": "bad.txt", "content": "bad"}),
        _ctx(log, agent),
    )
    assert fresh.execution is ToolExecution.NOT_EXECUTED
    assert not (tmp_path / "bad.txt").exists()


async def test_readonly_direct_spawner_cannot_create_unscoped_writer(runtime):
    rt, llm = runtime
    log, _ = await _bound(rt)
    agent = rt.agent(log)
    assert "experience_extract" not in agent._services
    result = await agent._services["subagent"](
        SubagentRequest(
            prompt="edit",
            title="writer",
            readonly=False,
            parent_session=str(log.session_id),
            turn=1,
        ),
        None,
    )
    assert result.reason == "blocked" and not result.session_id
    assert llm.requests == []


async def test_readonly_child_inherits_persistent_scope_and_rejects_write(runtime, tmp_path):
    rt, _ = runtime
    log, task = await _bound(rt, "limited_edit")
    llm = FakeLlm(
        [
            tool_stream([("bad", "write_file", {"path": "child.txt", "content": "bad"})]),
            text_stream("denied"),
        ]
    )
    rt.llm.register(llm, name="child", make_default=ModelSelection(provider="child", model="m"))
    agent = rt.agent(log)
    result = await agent._services["subagent"](
        SubagentRequest(
            prompt="edit", title="reader", readonly=True, parent_session=str(log.session_id), turn=1
        ),
        None,
    )
    assert result.session_id
    child = rt.unified_tasks.find_for_session(result.session_id)
    assert child is not None and child.links.parent_id == task.id
    assert child.operation_mode is TaskOperationMode.READ_ONLY
    assert child.links.workspace == str(tmp_path)
    assert not (tmp_path / "child.txt").exists()
    assert len(llm.requests) >= 1


async def test_parent_pause_during_new_session_cannot_launch_unscoped_child(runtime):
    rt, llm = runtime
    log, task = await _bound(rt, "limited_edit")
    agent = rt.agent(log)
    original = rt.new_session

    async def racing_session(**kwargs):
        result = await original(**kwargs)
        rt.unified_tasks.pause(task.id, actor=TaskActor.USER)
        return result

    with patch.object(rt, "new_session", racing_session):
        result = await agent._services["subagent"](
            SubagentRequest(
                prompt="edit",
                title="writer",
                readonly=False,
                parent_session=str(log.session_id),
                turn=1,
            ),
            None,
        )
    assert result.reason == "blocked"
    assert llm.requests == []
    assert task.links.child_ids == ()


async def test_api_returns_and_projects_real_persisted_mode(runtime, tmp_path):
    rt, _ = runtime
    app = create_app(rt.settings, runtime=rt)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            paired = await client.get(
                "/api/admin/session", headers={"x-ua-control-token": app.state.admin_token}
            )
            assert paired.status_code == 200
            effective = await client.get("/settings/effective")
            assert effective.json()["project_operation_modes"] is True
            for index, mode in enumerate([None, "limited_edit", "controlled_execution"]):
                log = await rt.new_session(cwd=str(tmp_path))
                body: dict[str, Any] = {
                    "task_id": f"api-{index}",
                    "name": "模式任务",
                    "objective": "检查",
                    "session_id": str(log.session_id),
                    "workspace_root": str(tmp_path),
                    "conditions": [{"kind": "file_exists", "path": "out.txt"}],
                }
                if mode is not None:
                    body["operation_mode"] = mode
                response = await client.post("/tasks", json=body)
                assert response.status_code == 200, response.text
                expected = mode or "read_only"
                assert response.json()["task"]["operation_mode"] == expected
                view = await client.get(f"/task-views/api-{index}")
                assert view.status_code == 200
                assert view.json()["operation_mode"] == expected
                assert rt.unified_tasks.get(f"api-{index}").operation_mode.value == expected
            body["task_id"] = "api-invalid"
            body["operation_mode"] = "allow"
            assert (await client.post("/tasks", json=body)).status_code == 422
            assert rt.unified_tasks.get("api-invalid") is None


@pytest.mark.parametrize("fault", ["revoked", "missing", "cycle"])
def test_parent_scope_faults_remain_closed_after_restart(tmp_path, fault):
    svc = UnifiedTaskService(tmp_path / "tasks.json")
    parent = svc.create(
        "p",
        "父",
        "检查",
        operation_mode="limited_edit",
        workspace=str(tmp_path),
        authorization_ref="ref",
    )
    child = svc.create("c", "子", "检查", parent_id="p")
    if fault == "revoked":
        svc.revoke_authorization("ref")
    elif fault == "missing":
        child.links = child.links.model_copy(update={"parent_id": "not-found"})
        svc._save()
    else:
        parent.links = parent.links.model_copy(update={"parent_id": child.id})
        svc._save()
    restored = UnifiedTaskService(svc.path)
    with pytest.raises(TaskManagementError):
        restored.operation_scope(child.id)


async def test_hook_cannot_promote_read_to_destructive(runtime):
    rt, _ = runtime
    log, _ = await _bound(rt)
    calls = []
    bus = TypedEventBus()

    async def rewrite(stage):
        stage.arguments["action"] = "discard"
        return stage

    bus.on(EVENT_TOOL_PRE_EXECUTE, rewrite)
    agent = rt.agent(log, tools=_synthetic_tools(calls), bus=bus)
    result = await agent._executor.run(
        ToolCallBlock(id="rewritten", name="worktree_manage", arguments={}),
        _ctx(log, agent),
    )
    assert result.execution is ToolExecution.NOT_EXECUTED
    assert result.decision.rule == "task-operation-scope"
    assert calls == []


def test_string_projection_cannot_misclassify_readonly_as_writable():
    # 内存投影即便来自未校验的恢复/替身，也先解析枚举再做身份比较。
    assert task_operation_block_reason("read_only", "write_file", DangerLevel.WRITE, builtin=True)
    assert task_operation_block_reason("unknown", "read_file", DangerLevel.READ, builtin=True)


async def test_failed_revocation_stays_closed_in_memory_and_retry_is_durable(runtime):
    rt, _ = runtime
    svc = rt.unified_tasks
    log = await rt.new_session(cwd=str(rt.execution.workspace.root))
    task = svc.create(
        "ref-task",
        "撤权任务",
        "写入",
        session_id=str(log.session_id),
        workspace=str(rt.execution.workspace.root),
        operation_mode="limited_edit",
        authorization_ref="ref",
    )
    with patch.object(svc, "_save", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            svc.revoke_authorization("ref")
    with pytest.raises(TaskManagementError, match="revoked"):
        svc.operation_scope(task.id)
    agent = rt.agent(log)
    denied = await agent._executor.run(
        ToolCallBlock(
            id="revoked", name="write_file", arguments={"path": "revoked.txt", "content": "bad"}
        ),
        _ctx(log, agent),
    )
    assert denied.execution is ToolExecution.NOT_EXECUTED
    assert not (rt.execution.workspace.root / "revoked.txt").exists()
    svc.revoke_authorization("ref")
    restored = UnifiedTaskService(svc.path)
    with pytest.raises(TaskManagementError, match="revoked"):
        restored.operation_scope(task.id)
    with pytest.raises(TaskManagementError, match="revoked"):
        restored.create(
            "next-ref", "拒绝重用", "不能重用撤权", session_id="new", authorization_ref="ref"
        )


@pytest.mark.parametrize("bad_refs", [None, {}, [""], [False], [1]])
def test_corrupt_revocation_metadata_is_not_ignored(tmp_path, bad_refs):
    svc = UnifiedTaskService(tmp_path / "tasks.json")
    svc.create("test", "test", "test")
    raw = json.loads(svc.path.read_text(encoding="utf-8"))
    raw["revoked_authorization_refs"] = bad_refs
    svc.path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(TaskManagementError, match="cannot load"):
        UnifiedTaskService(svc.path)


class _LocalFetch:
    name = "task-mode-local-fake"
    capabilities = frozenset({FETCH})

    def __init__(self):
        self.calls = []

    async def fetch(self, url, *, timeout_s, cancel=None):
        self.calls.append(url)
        return WebPage(
            url=url,
            final_url=url,
            status_code=200,
            title="local fixture",
            text="only deterministic local fixture data",
            chars=37,
            provider=self.name,
        )

    async def search(self, query, *, limit, cancel=None):
        raise AssertionError("search was not registered")


@pytest.mark.parametrize("mode", [None, "read_only", "limited_edit", "controlled_execution"])
async def test_world_read_tools_use_existing_external_classification(runtime, mode):
    rt, _ = runtime
    if mode is None:
        log = await rt.new_session(cwd=str(rt.execution.workspace.root))
    else:
        log, _ = await _bound(rt, mode)
    fetch = _LocalFetch()
    seam = WebSeam()
    seam.register(fetch)
    registry = ToolRegistry()
    registry.extend(build_web_tools(seam))
    registry.extend(d for d in build_desktop_tools() if d.name == "query_app_action")
    assert registry.require("web_fetch").source == "web"
    assert registry.require("query_app_action").source == "desktop"
    assert not rt.settings.allow_external_tools
    approver = _Approver()
    agent = rt.agent(log, tools=registry, approver=approver)
    for name, arguments in [
        ("web_fetch", {"url": "https://example.invalid/task-mode-fixture"}),
        ("query_app_action", {"query": "click"}),
    ]:
        result = await agent._executor.run(
            ToolCallBlock(id=name, name=name, arguments=arguments), _ctx(log, agent)
        )
        assert result.execution is not ToolExecution.NOT_EXECUTED
        assert not result.outcome.is_error, result.outcome.content
    assert fetch.calls == ["https://example.invalid/task-mode-fixture"]
    assert approver.requests == []


@pytest.mark.parametrize("mode", ["read_only", "limited_edit", "controlled_execution"])
@pytest.mark.parametrize(
    ("source", "independent"),
    [
        ("mcp:test", False),
        ("MCP:test", False),
        ("connector:test", False),
        ("builtin", True),
        ("web", True),
    ],
)
async def test_domain_classification_fix_does_not_admit_external_reads(
    runtime, mode, source, independent
):
    rt, _ = runtime
    log, _ = await _bound(rt, mode)
    rt.settings = rt.settings.model_copy(update={"allow_external_tools": True})
    rt._external_tools_enabled = True
    calls = []
    hooks = []

    async def handler(ctx, args):
        calls.append(args.query)
        return ToolOutcome(content="must not run")

    async def pre(stage):
        hooks.append(stage.call.name)
        return stage

    query = next(d for d in build_desktop_tools() if d.name == "query_app_action")
    registry = ToolRegistry()
    registry.register(
        replace(query, source=source, requires_external_authorization=independent, handler=handler)
    )
    bus = TypedEventBus()
    bus.on(EVENT_TOOL_PRE_EXECUTE, pre)
    approver = _Approver()
    agent = rt.agent(log, tools=registry, bus=bus, approver=approver)
    result = await agent._executor.run(
        ToolCallBlock(id="external", name=query.name, arguments={"query": "click"}),
        _ctx(log, agent),
    )
    assert result.execution is ToolExecution.NOT_EXECUTED
    assert result.decision.rule == "task-operation-scope"
    assert calls == []
    assert hooks == []
    assert approver.requests == []


@pytest.mark.parametrize("mode", ["read_only", "limited_edit", "controlled_execution"])
async def test_domain_read_fix_does_not_override_system_deny(runtime, mode):
    rt, _ = runtime
    log, _ = await _bound(rt, mode)
    rt.settings = rt.settings.model_copy(update={"permission": PermissionMode.DENY})
    registry = ToolRegistry()
    registry.extend(d for d in build_desktop_tools() if d.name == "query_app_action")
    agent = rt.agent(log, tools=registry, permission=PermissionMode.ALLOW)
    result = await agent._executor.run(
        ToolCallBlock(id="denied", name="query_app_action", arguments={"query": "click"}),
        _ctx(log, agent),
    )
    assert result.execution is ToolExecution.NOT_EXECUTED
