"""审批记忆：同一 turn 内，同名工具批准过一次就不再问。

边界必须说清楚，否则会往两个方向滑：

- 记太宽（跨 turn）→ "昨天允许过开灯，今天开机就能开"，用户对授权的心智是"那一次"；
- 记太窄（每次）→ "打开客厅、卧室、厨房的灯"弹三次确认，用户会把弹窗当噪音点掉，
  这才是真正的安全问题。

高风险动作（开门、支付、发消息）单独收紧，靠 `always_confirm` 与 `Rule.remember` 声明，
不在执行器里写死工具名。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from pydantic import BaseModel

from universal_agent.agent.intelligence.contracts.types import ToolCallBlock
from universal_agent.agent.kernel.types.clock import SystemClock
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.definitions import build_default_tools
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.infrastructure.execution.local import LocalExecution, Workspace
from universal_agent.security.policy.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    DangerLevel,
    DecisionKind,
    PermissionMode,
    Policy,
    Rule,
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


def build(
    tmp_path: Path,
    *,
    rules: tuple[Rule, ...] = (),
    approver: CountingApprover | None = None,
    remember: bool = True,
    always_confirm: bool = False,
) -> tuple[ToolExecutor, CountingApprover]:
    execution = LocalExecution(Workspace(tmp_path))
    registry = ToolRegistry()
    registry.extend(build_default_tools(execution))

    async def touch(ctx: ToolContext, args: object) -> ToolOutcome:
        return ToolOutcome(content="ok")

    registry.register(
        ToolDefinition(
            name="door_unlock",
            description="开门（不可撤销）",
            args_model=EmptyArgs,
            handler=touch,
            danger=DangerLevel.DESTRUCTIVE,
            always_confirm=always_confirm,
        )
    )
    watcher = approver or CountingApprover()
    executor = ToolExecutor(
        registry,
        Policy(mode=PermissionMode.ASK, rules=rules),
        approver=watcher,
        clock=SystemClock(),
        remember_approvals=remember,
    )
    return executor, watcher


def ctx() -> ToolContext:
    return ToolContext(session_id="s_test", turn=1, step=1)


def write(call_id: str, path: str) -> ToolCallBlock:
    return ToolCallBlock(id=call_id, name="write_file", arguments={"path": path, "content": "x"})


async def test_same_tool_asked_once_per_turn(tmp_path: Path) -> None:
    executor, approver = build(tmp_path)
    executor.begin_turn(1)

    # 同一目标（a.txt）本轮复用授权：只问一次。
    await executor.run(write("c1", "a.txt"), ctx())
    await executor.run(write("c2", "a.txt"), ctx())
    assert len(approver.requests) == 1

    # 不同目标必须重新审批：批准写 a.txt 不能放行写 b.txt/c.txt（S-05 资源绑定）。
    await executor.run(write("c3", "b.txt"), ctx())
    await executor.run(write("c4", "c.txt"), ctx())
    assert len(approver.requests) == 3

    # 记忆不是"跳过执行"，是"跳过询问"——四份文件都真的写了。
    assert all((tmp_path / name).exists() for name in ("a.txt", "b.txt", "c.txt"))


async def test_memory_resets_next_turn(tmp_path: Path) -> None:
    executor, approver = build(tmp_path)
    executor.begin_turn(1)
    await executor.run(write("c1", "a.txt"), ctx())
    executor.begin_turn(2)
    await executor.run(write("c2", "b.txt"), ctx())

    assert len(approver.requests) == 2


async def test_always_confirm_ignores_memory(tmp_path: Path) -> None:
    """开门、支付这类动作即使本轮批准过，也要再问一次。"""
    executor, approver = build(tmp_path, always_confirm=True)
    executor.begin_turn(1)
    call = ToolCallBlock(id="d1", name="door_unlock", arguments={})
    await executor.run(call, ctx())
    await executor.run(call, ctx())
    assert len(approver.requests) == 2


async def test_rule_can_disable_memory(tmp_path: Path) -> None:
    """策略可以按规则收紧，不需要改执行器。"""
    rule = Rule(tool="write_file", decision=DecisionKind.ASK, remember=False)
    executor, approver = build(tmp_path, rules=(rule,))
    executor.begin_turn(1)
    await executor.run(write("c1", "a.txt"), ctx())
    await executor.run(write("c2", "b.txt"), ctx())
    assert len(approver.requests) == 2


async def test_global_switch_off(tmp_path: Path) -> None:
    executor, approver = build(tmp_path, remember=False)
    executor.begin_turn(1)
    await executor.run(write("c1", "a.txt"), ctx())
    await executor.run(write("c2", "b.txt"), ctx())
    assert len(approver.requests) == 2


async def test_denial_is_not_remembered(tmp_path: Path) -> None:
    """拒绝不能被记住：否则用户拒绝一次之后，本轮再也不能用这个工具，
    而界面不会告诉他为什么。"""
    executor, approver = build(tmp_path, approver=CountingApprover(approved=False))
    executor.begin_turn(1)
    first = await executor.run(write("c1", "a.txt"), ctx())
    second = await executor.run(write("c2", "b.txt"), ctx())

    assert first.outcome.is_error and second.outcome.is_error
    assert len(approver.requests) == 2


async def test_memory_is_not_reused_when_same_name_escalates_danger(tmp_path: Path) -> None:
    """同一 turn 内同名工具被重新注册成更高危险等级时必须重新询问。

    审批记忆的键包含危险等级：声明不变时仍是"同名只问一次"，但配置重载 / 插件替换
    把 WRITE 提升成 DESTRUCTIVE 时，之前那次低风险批准不能被扩大成对高风险动作的授权。
    """
    executor, approver = build(tmp_path)
    executor.begin_turn(1)

    async def ok(ctx: ToolContext, args: object) -> ToolOutcome:
        return ToolOutcome(content="ok")

    low = ToolDefinition(
        name="door_unlock",
        description="低风险版本",
        args_model=EmptyArgs,
        handler=ok,
        danger=DangerLevel.WRITE,
    )
    executor.registry.register(low, replace=True)
    call = ToolCallBlock(id="c1", name="door_unlock", arguments={})
    await executor.run(call, ctx())
    assert len(approver.requests) == 1

    executor.registry.register(replace(low, danger=DangerLevel.DESTRUCTIVE), replace=True)
    await executor.run(ToolCallBlock(id="c2", name="door_unlock", arguments={}), ctx())
    assert len(approver.requests) == 2
