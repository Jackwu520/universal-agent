"""Tool Runtime 测试：校验、权限、执行、超时、取消、并行闸门。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from pydantic import BaseModel

from universal_agent.execution.local import LocalExecution, Workspace
from universal_agent.kernel.cancel import CancelCause, Cancelled, CancelToken
from universal_agent.kernel.clock import SystemClock
from universal_agent.kernel.errors import ErrorCode
from universal_agent.llm.types import ToolCallBlock
from universal_agent.policy.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    DangerLevel,
    DecisionKind,
    PermissionMode,
    Policy,
    Rule,
)
from universal_agent.tools.builtin import build_default_tools
from universal_agent.tools.executor import ToolExecutor
from universal_agent.tools.registry import ToolNameError, ToolRegistry, sanitize_tool_name
from universal_agent.tools.types import ToolContext, ToolDefinition, ToolOutcome


class ScriptedApprover:
    def __init__(self, *outcomes: ApprovalOutcome) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return self._outcomes.pop(0)


def build(
    tmp_path: Path, *, mode: PermissionMode = PermissionMode.ALLOW,
    rules: tuple[Rule, ...] = (), approver: ScriptedApprover | None = None,
) -> tuple[ToolExecutor, LocalExecution]:
    execution = LocalExecution(Workspace(tmp_path))
    registry = ToolRegistry()
    registry.extend(build_default_tools(execution))
    executor = ToolExecutor(
        registry,
        Policy(mode=mode, rules=rules),
        approver=approver,
        clock=SystemClock(),
    )
    return executor, execution


def call(name: str, **arguments: object) -> ToolCallBlock:
    return ToolCallBlock(id=f"c_{name}", name=name, arguments=dict(arguments))


def ctx(cancel: CancelToken | None = None) -> ToolContext:
    return ToolContext(session_id="s_test", turn=1, step=1, cancel=cancel)


async def test_unknown_tool(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    run = await executor.run(call("nope"), ctx())
    assert run.outcome.code == ErrorCode.TOOL_NOT_FOUND
    assert run.outcome.is_error


async def test_invalid_arguments_are_reported_not_raised(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    run = await executor.run(call("read_file", wrong="x"), ctx())
    assert run.outcome.code == ErrorCode.TOOL_INVALID_ARGUMENTS
    assert "path" in run.outcome.content


async def test_malformed_json_arguments(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    bad = ToolCallBlock(
        id="c1", name="read_file", arguments={}, arguments_error="Expecting value"
    )
    run = await executor.run(bad, ctx())
    assert run.outcome.code == ErrorCode.TOOL_INVALID_ARGUMENTS


async def test_write_read_edit_roundtrip(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    assert (await executor.run(call("write_file", path="a/b.txt", content="hello\nworld"), ctx())).outcome.is_error is False
    read = await executor.run(call("read_file", path="a/b.txt"), ctx())
    assert "1| hello" in read.outcome.content
    edit = await executor.run(call("edit_file", path="a/b.txt", old_string="world", new_string="agent"), ctx())
    assert edit.outcome.is_error is False
    assert (tmp_path / "a" / "b.txt").read_text(encoding="utf-8") == "hello\nagent"


async def test_edit_requires_unique_match(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    (tmp_path / "d.txt").write_text("x x", encoding="utf-8")
    run = await executor.run(call("edit_file", path="d.txt", old_string="x", new_string="y"), ctx())
    assert run.outcome.is_error
    assert "matches 2 times" in run.outcome.content


async def test_path_escape_is_blocked(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    run = await executor.run(call("read_file", path="../../etc/passwd"), ctx())
    assert run.outcome.code == ErrorCode.EXEC_PATH_ESCAPE


async def test_readonly_mode_blocks_write(tmp_path: Path) -> None:
    executor, _ = build(tmp_path, mode=PermissionMode.READONLY)
    run = await executor.run(call("write_file", path="x.txt", content="1"), ctx())
    assert run.outcome.code == ErrorCode.TOOL_DENIED
    assert not (tmp_path / "x.txt").exists()


async def test_approval_can_allow(tmp_path: Path) -> None:
    approver = ScriptedApprover(ApprovalOutcome(approved=True))
    executor, _ = build(tmp_path, mode=PermissionMode.ASK, approver=approver)
    run = await executor.run(call("write_file", path="x.txt", content="1"), ctx())
    assert run.outcome.is_error is False
    assert approver.requests[0].tool == "write_file"
    assert approver.requests[0].danger is DangerLevel.WRITE


async def test_approval_can_deny(tmp_path: Path) -> None:
    approver = ScriptedApprover(ApprovalOutcome(approved=False, note="不同意"))
    executor, _ = build(tmp_path, mode=PermissionMode.ASK, approver=approver)
    run = await executor.run(call("write_file", path="x.txt", content="1"), ctx())
    assert run.outcome.code == ErrorCode.TOOL_DENIED
    assert "不同意" in run.outcome.content
    assert not (tmp_path / "x.txt").exists()


async def test_rule_overrides_mode(tmp_path: Path) -> None:
    rules = (Rule(tool="shell", decision=DecisionKind.DENY, note="不许跑命令"),)
    executor, _ = build(tmp_path, mode=PermissionMode.ALLOW, rules=rules)
    run = await executor.run(call("shell", command="echo hi"), ctx())
    assert run.outcome.code == ErrorCode.TOOL_DENIED
    assert "不许跑命令" in run.outcome.content


async def test_shell_success_and_failure(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    ok = await executor.run(call("shell", command="echo hello"), ctx())
    assert "hello" in ok.outcome.content
    assert ok.outcome.is_error is False
    bad = await executor.run(call("shell", command="exit 3"), ctx())
    assert bad.outcome.is_error is True
    assert "exit_code: 3" in bad.outcome.content


async def test_shell_timeout(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    run = await executor.run(
        call("shell", command="python -c \"import time; time.sleep(5)\"", timeout_s=1), ctx()
    )
    assert run.outcome.code == ErrorCode.TOOL_TIMEOUT
    assert run.duration_ms < 4000


async def test_shell_cancel(tmp_path: Path) -> None:
    executor, _ = build(tmp_path)
    token = CancelToken()
    loop = asyncio.get_running_loop()
    loop.call_later(0.3, lambda: token.cancel(CancelCause.USER))
    try:
        await executor.run(
            call("shell", command="python -c \"import time; time.sleep(10)\"", timeout_s=30),
            ctx(token),
        )
    except Cancelled as exc:
        assert exc.cause is CancelCause.USER
    else:  # pragma: no cover - 没被取消就是 bug
        raise AssertionError("shell was not cancelled")


async def test_tool_exception_becomes_result(tmp_path: Path) -> None:
    class Args(BaseModel):
        pass

    async def boom(context: ToolContext, args: Args) -> ToolOutcome:
        raise RuntimeError("kaboom")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(name="boom", description="x", args_model=Args, handler=boom)
    )
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW))
    run = await executor.run(call("boom"), ctx())
    assert run.outcome.code == ErrorCode.TOOL_FAILED
    assert "kaboom" in run.outcome.content


async def test_parallel_only_when_all_safe(tmp_path: Path) -> None:
    trace: list[str] = []

    class Args(BaseModel):
        pass

    def make(name: str, *, safe: bool) -> ToolDefinition:
        async def handler(context: ToolContext, args: Args) -> ToolOutcome:
            trace.append(f"start:{name}")
            await asyncio.sleep(0.05)
            trace.append(f"end:{name}")
            return ToolOutcome(content=name)

        return ToolDefinition(
            name=name, description="x", args_model=Args, handler=handler, concurrency_safe=safe
        )

    registry = ToolRegistry()
    registry.register(make("slow_a", safe=True))
    registry.register(make("slow_b", safe=True))
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW))

    runs = await executor.run_batch([call("slow_a"), call("slow_b")], ctx())
    assert [r.outcome.content for r in runs] == ["slow_a", "slow_b"]
    # 并行：两个都 starт 之后才有 end。
    assert trace[:2] == ["start:slow_a", "start:slow_b"]

    trace.clear()
    runs = await executor.run_batch([call("slow_a"), call("slow_a")], ctx())
    assert len(runs) == 2  # 同名两次仍然各自执行


async def test_unsafe_tools_run_sequentially(tmp_path: Path) -> None:
    trace: list[str] = []

    class Args(BaseModel):
        pass

    async def handler(context: ToolContext, args: Args) -> ToolOutcome:
        trace.append("start")
        await asyncio.sleep(0.01)
        trace.append("end")
        return ToolOutcome(content="x")

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(name="unsafe", description="x", args_model=Args, handler=handler)
    )
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW))
    await executor.run_batch([call("unsafe"), call("unsafe")], ctx())
    assert trace == ["start", "end", "start", "end"]


def test_tool_name_sanitization() -> None:
    assert sanitize_tool_name("fs.read_file") == "fs_read_file"
    assert sanitize_tool_name("读取 文件") == "tool"
    assert sanitize_tool_name("ok_name-1") == "ok_name-1"


def test_duplicate_registration_rejected() -> None:
    from pydantic import BaseModel

    class Args(BaseModel):
        pass

    async def handler(context: ToolContext, args: Args) -> ToolOutcome:
        return ToolOutcome(content="")

    registry = ToolRegistry()
    registry.register(ToolDefinition(name="dup", description="x", args_model=Args, handler=handler))
    try:
        registry.register(
            ToolDefinition(name="dup", description="y", args_model=Args, handler=handler)
        )
    except ToolNameError:
        pass
    else:  # pragma: no cover
        raise AssertionError("duplicate tool was accepted")
