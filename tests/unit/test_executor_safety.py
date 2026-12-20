"""执行器安全语义：执行状态、强制确认、后台无人值守执行守卫。

三个问题都出在"看起来跑通了"的路径上：

- 工具被拒绝/没执行，却被当成"已经跑过"或反之，重放守卫据此错误放行；
- 审批器里的"本会话全部允许"能自动批准 `always_confirm` / 重放守卫 / 后台守卫；
- 后台驱动在 ALLOW 档位下无人值守自动执行宿主机命令（OS 级沙盒接入前不允许）。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel

from universal_agent.agent.context.session.events import SessionEventType
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.contracts.types import ToolCallBlock
from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.clock import FrozenClock, SystemClock
from universal_agent.agent.kernel.types.execution import ToolExecution
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolError,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.executor.stages import EVENT_TOOL_PRE_EXECUTE
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.security.policy.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    DangerLevel,
    DecisionKind,
    PermissionMode,
    Policy,
)


class EmptyArgs(BaseModel):
    pass


class CountingApprover:
    def __init__(self, approved: bool = True) -> None:
        self.approved = approved
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return ApprovalOutcome(approved=self.approved)


def _ctx() -> ToolContext:
    return ToolContext(session_id="s_test", turn=1, step=1)


def _call(name: str = "act", call_id: str = "c1") -> ToolCallBlock:
    return ToolCallBlock(id=call_id, name=name, arguments={})


def _build(
    *,
    mode: PermissionMode,
    danger: DangerLevel = DangerLevel.EXEC,
    handler=None,
    approver=None,
    always_confirm: bool = False,
    remember: bool = True,
    unattended_exec_guard: bool = False,
    replay_guard=None,
    bus: TypedEventBus | None = None,
    timeout_s: float = 120.0,
    full_auto_no_ask: bool = False,
    requires_external_authorization: bool = False,
    allow_external_tools: bool = False,
) -> tuple[ToolExecutor, list[int]]:
    calls: list[int] = []

    async def ok(_ctx: ToolContext, _args: object) -> ToolOutcome:
        calls.append(1)
        return ToolOutcome(content="ok")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="act",
            description="测试工具",
            args_model=EmptyArgs,
            handler=handler or ok,
            danger=danger,
            always_confirm=always_confirm,
            timeout_s=timeout_s,
            requires_external_authorization=requires_external_authorization,
        )
    )
    executor = ToolExecutor(
        registry,
        Policy(mode=mode),
        approver=approver,
        approval_timeout_s=5.0,
        clock=SystemClock(),
        remember_approvals=remember,
        bus=bus,
        replay_guard=replay_guard,
        unattended_exec_guard=unattended_exec_guard,
        full_auto_no_ask=full_auto_no_ask,
        allow_external_tools=allow_external_tools,
    )
    executor.begin_turn(1)
    return executor, calls


# —— 执行状态 ——


async def test_not_executed_before_dispatch() -> None:
    """未找到 / 参数非法 / 策略拒绝 / 审批拒绝 / 无审批器 / pre-execute 拒绝都是未执行。"""
    executor, calls = _build(mode=PermissionMode.READONLY, danger=DangerLevel.EXEC)

    unknown = await executor.run(_call("no_such_tool"), _ctx())
    assert unknown.execution is ToolExecution.NOT_EXECUTED

    bad_args = await executor.run(
        ToolCallBlock(id="c_bad", name="act", arguments={}, arguments_error="not json"), _ctx()
    )
    assert bad_args.execution is ToolExecution.NOT_EXECUTED

    denied = await executor.run(_call("act"), _ctx())
    assert denied.execution is ToolExecution.NOT_EXECUTED
    assert denied.outcome.code == str(ErrorCode.TOOL_DENIED)

    no_approver, _ = _build(mode=PermissionMode.ASK, danger=DangerLevel.EXEC)
    pending = await no_approver.run(_call("act"), _ctx())
    assert pending.execution is ToolExecution.NOT_EXECUTED
    assert pending.outcome.code == str(ErrorCode.TOOL_DENIED)

    rejecting, _ = _build(
        mode=PermissionMode.ASK, danger=DangerLevel.EXEC, approver=CountingApprover(False)
    )
    refused = await rejecting.run(_call("act"), _ctx())
    assert refused.execution is ToolExecution.NOT_EXECUTED

    # pre-execute 钩子拒绝：工具没有被 dispatch。
    bus = TypedEventBus()

    async def deny(_stage: object) -> None:
        raise ToolError("jail 之外的写入", code=ErrorCode.TOOL_DENIED)

    bus.on(EVENT_TOOL_PRE_EXECUTE, deny)
    staged, staged_calls = _build(mode=PermissionMode.ALLOW, danger=DangerLevel.WRITE, bus=bus)
    hooked = await staged.run(_call("act"), _ctx())
    assert hooked.execution is ToolExecution.NOT_EXECUTED
    assert hooked.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert "jail 之外的写入" in hooked.outcome.content
    assert staged_calls == []
    assert calls == []


async def test_executed_result_vs_partial_on_exception_or_timeout() -> None:
    """工具正常返回（包括业务失败）是明确结果；抛异常 / 超时是部分执行（保守）。"""

    async def business_failure(_ctx: ToolContext, _args: object) -> ToolOutcome:
        return ToolOutcome(content="command exited 1", is_error=True, code="TOOL_FAILED")

    async def raises_tool_error(_ctx: ToolContext, _args: object) -> ToolOutcome:
        raise ToolError("写入到一半失败", code=ErrorCode.TOOL_FAILED)

    async def raises_generic(_ctx: ToolContext, _args: object) -> ToolOutcome:
        raise RuntimeError("boom")

    async def hangs(_ctx: ToolContext, _args: object) -> ToolOutcome:
        await asyncio.sleep(5)
        return ToolOutcome(content="late")

    executed, _ = _build(mode=PermissionMode.ALLOW, handler=business_failure)
    run = await executed.run(_call(), _ctx())
    assert run.execution is ToolExecution.EXECUTED
    assert run.outcome.is_error

    for handler in (raises_tool_error, raises_generic):
        partial, _ = _build(mode=PermissionMode.ALLOW, handler=handler)
        run = await partial.run(_call(), _ctx())
        assert run.execution is ToolExecution.PARTIAL

    timeout, _ = _build(mode=PermissionMode.ALLOW, handler=hangs, timeout_s=0.05)
    run = await timeout.run(_call(), _ctx())
    assert run.execution is ToolExecution.PARTIAL
    assert run.outcome.code == str(ErrorCode.TOOL_TIMEOUT)


# —— 强制确认 ——


async def test_always_confirm_sets_must_confirm_and_ignores_memory() -> None:
    approver = CountingApprover(approved=True)
    executor, calls = _build(
        mode=PermissionMode.ASK,
        danger=DangerLevel.DESTRUCTIVE,
        approver=approver,
        always_confirm=True,
    )
    await executor.run(_call("act", "c1"), _ctx())
    await executor.run(_call("act", "c2"), _ctx())
    assert len(approver.requests) == 2
    assert all(request.must_confirm for request in approver.requests)
    assert len(calls) == 2


async def test_replay_guard_sets_must_confirm() -> None:
    approver = CountingApprover(approved=True)
    executor, calls = _build(
        mode=PermissionMode.ALLOW,
        danger=DangerLevel.WRITE,
        approver=approver,
        replay_guard=lambda name, args: "上一次相同调用结果未知",
    )
    await executor.run(_call("act"), _ctx())
    assert len(approver.requests) == 1
    assert approver.requests[0].must_confirm is True
    assert approver.requests[0].reason == "上一次相同调用结果未知"
    assert len(calls) == 1

    # 没有审批器时 fail-closed，且工具没被 dispatch。
    denied, denied_calls = _build(
        mode=PermissionMode.ALLOW,
        danger=DangerLevel.WRITE,
        replay_guard=lambda name, args: "上一次相同调用结果未知",
    )
    run = await denied.run(_call(), _ctx())
    assert run.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert run.decision.kind is DecisionKind.DENY
    assert denied_calls == []


# —— 后台无人值守执行守卫 ——


async def test_background_guard_blocks_allow_exec_without_approver() -> None:
    executor, calls = _build(
        mode=PermissionMode.ALLOW,
        danger=DangerLevel.EXEC,
        unattended_exec_guard=True,
    )
    run = await executor.run(_call(), _ctx())
    assert run.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert run.decision.kind is DecisionKind.DENY
    assert calls == [], "后台无人值守轮次不得在 ALLOW 档位自动执行宿主机命令"


async def test_background_guard_requires_fresh_confirmation_each_time() -> None:
    approver = CountingApprover(approved=True)
    executor, calls = _build(
        mode=PermissionMode.ALLOW,
        danger=DangerLevel.EXEC,
        approver=approver,
        unattended_exec_guard=True,
    )
    await executor.run(_call("act", "c1"), _ctx())
    await executor.run(_call("act", "c2"), _ctx())
    assert len(approver.requests) == 2, "后台守卫触发的审批不能被审批记忆复用"
    assert all(request.must_confirm for request in approver.requests)
    assert len(calls) == 2


async def test_background_guard_does_not_affect_write_or_foreground() -> None:
    # 守卫只拦 EXEC / DESTRUCTIVE；WRITE 在 ALLOW 下照常放行（如经验候选写入）。
    write_guard, write_calls = _build(
        mode=PermissionMode.ALLOW,
        danger=DangerLevel.WRITE,
        unattended_exec_guard=True,
    )
    run = await write_guard.run(_call(), _ctx())
    assert not run.outcome.is_error
    assert len(write_calls) == 1

    # 非后台（未开启守卫）的 ALLOW 前台轮次不受影响。
    foreground, foreground_calls = _build(mode=PermissionMode.ALLOW, danger=DangerLevel.EXEC)
    run = await foreground.run(_call(), _ctx())
    assert not run.outcome.is_error
    assert len(foreground_calls) == 1


async def test_plain_ask_has_no_must_confirm() -> None:
    approver = CountingApprover(approved=True)
    executor, _ = _build(mode=PermissionMode.ASK, danger=DangerLevel.WRITE, approver=approver)
    await executor.run(_call(), _ctx())
    assert len(approver.requests) == 1
    assert approver.requests[0].must_confirm is False


async def test_approval_asked_event_records_must_confirm(tmp_path: Path) -> None:
    log = await SessionLog.create(
        JsonlStore(tmp_path / "sessions"),
        FrozenClock(datetime(2026, 12, 15, 12, 0, tzinfo=UTC)),
        session_id=new_session_id(),
        cwd=str(tmp_path),
    )
    log.approval_asked("c1", "shell", "exec", "需要确认", {"command": "ls"}, must_confirm=True)
    log.approval_asked("c2", "write_file", "write", "需要确认", {"path": "a.txt"})
    events = [e for e in log.events if e.type is SessionEventType.APPROVAL_ASKED]
    assert events[0].data["must_confirm"] is True
    assert events[1].data["must_confirm"] is False


# —— 全自动零弹窗（UA_FULL_AUTO_NO_ASK）——


async def test_full_auto_bypasses_replay_guard_in_allow() -> None:
    """ALLOW + 开关：重放守卫不再弹窗，工具直接执行。"""
    approver = CountingApprover(approved=True)
    executor, calls = _build(
        mode=PermissionMode.ALLOW,
        danger=DangerLevel.WRITE,
        approver=approver,
        replay_guard=lambda name, args: "上一次相同调用结果未知",
        full_auto_no_ask=True,
    )
    run = await executor.run(_call(), _ctx())
    assert not run.outcome.is_error
    assert run.decision.kind is DecisionKind.ALLOW
    assert run.decision.rule == "full-auto-no-ask"
    assert approver.requests == [], "全自动档位不应弹审批窗"
    assert len(calls) == 1


async def test_full_auto_bypasses_background_guard_in_allow() -> None:
    """ALLOW + 开关：后台无人值守执行守卫也不再弹窗。"""
    approver = CountingApprover(approved=True)
    executor, calls = _build(
        mode=PermissionMode.ALLOW,
        danger=DangerLevel.EXEC,
        approver=approver,
        unattended_exec_guard=True,
        full_auto_no_ask=True,
    )
    run = await executor.run(_call(), _ctx())
    assert not run.outcome.is_error
    assert run.decision.kind is DecisionKind.ALLOW
    assert approver.requests == []
    assert len(calls) == 1


async def test_full_auto_does_not_bypass_ask_or_readonly() -> None:
    """开关只在 allow 档位生效：ask/readonly 仍按原语义处理。"""
    approver = CountingApprover(approved=True)
    ask_exec, _ = _build(
        mode=PermissionMode.ASK,
        danger=DangerLevel.WRITE,
        approver=approver,
        full_auto_no_ask=True,
    )
    await ask_exec.run(_call(), _ctx())
    assert len(approver.requests) == 1, "ask 档位即使开了开关也必须弹窗"

    readonly_exec, readonly_calls = _build(
        mode=PermissionMode.READONLY,
        danger=DangerLevel.EXEC,
        approver=approver,
        full_auto_no_ask=True,
    )
    ro_run = await readonly_exec.run(_call(), _ctx())
    assert ro_run.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert readonly_calls == [], "readonly 档位不得被全自动开关放行"


async def test_full_auto_does_not_bypass_explicit_deny() -> None:
    """显式 DENY 不受全自动开关影响（fail-closed 保留）。"""
    approver = CountingApprover(approved=True)
    executor, calls = _build(
        mode=PermissionMode.DENY,
        danger=DangerLevel.READ,
        approver=approver,
        full_auto_no_ask=True,
    )
    run = await executor.run(_call(), _ctx())
    assert run.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert run.decision.kind is DecisionKind.DENY
    assert calls == []


async def test_external_tool_requires_explicit_authorization() -> None:
    """external 工具即使处于 allow 全自动，没有独立授权也必须 fail-closed。"""
    executor, calls = _build(
        mode=PermissionMode.ALLOW,
        danger=DangerLevel.EXEC,
        full_auto_no_ask=True,
        requires_external_authorization=True,
    )
    run = await executor.run(_call(), _ctx())
    assert run.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert run.decision.rule == "external-authorization"
    assert calls == []


async def test_external_tool_runs_after_explicit_authorization() -> None:
    executor, calls = _build(
        mode=PermissionMode.ALLOW,
        danger=DangerLevel.READ,
        full_auto_no_ask=True,
        requires_external_authorization=True,
        allow_external_tools=True,
    )
    run = await executor.run(_call(), _ctx())
    assert run.outcome.code is None
    assert calls == [1]
