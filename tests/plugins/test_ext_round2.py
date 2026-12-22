"""收尾复核新增的两处修复（各 1~2 例，控制在测试预算内）：

1. Skill 激活集合随既有任务边界重置释放（`_reset_task_runtime` → `ContextSource.reset_task_state`）；
2. 全自动（ALLOW + full_auto_no_ask）下，删除类工具 / 破坏性命令仍按 R4 强制确认。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from pydantic import BaseModel

from universal_agent.agent.loop import Agent
from universal_agent.kernel.clock import SystemClock
from universal_agent.kernel.execution import ToolExecution
from universal_agent.model.types import ToolCallBlock
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    DangerLevel,
    DecisionKind,
    PermissionMode,
    Policy,
)
from universal_agent.security.policy import UnifiedAuthorizationPolicy
from universal_agent.security.service import AuthorizationService
from universal_agent.skill.skill import SkillRegistry, SkillSource
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import ToolRegistry
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome


def _write_skill(root: Path, name: str = "alpha") -> None:
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: 演示技能\n---\n\nBODY_SENTINEL {name}\n",
        encoding="utf-8",
    )


def test_skill_activation_cleared_by_task_reset_and_reloadable(tmp_path: Path) -> None:
    _write_skill(tmp_path, "alpha")
    registry = SkillRegistry.load_dir(tmp_path)
    source = SkillSource(registry, session_id="s_task")
    source.activate("alpha")
    block = source.contribute()
    assert block is not None and "BODY_SENTINEL alpha" in block.body

    # 真实钩子：Agent._reset_task_runtime（任务结束/切换时调用）会通知每个来源。
    loop = SimpleNamespace(
        _sources=[source],
        _loaded_tools={"tool_a"},
        _task_state_cache="cached",
        _task_state_note="n",
        _task_dynamic_note="n",
        _brief_change_hint="h",
    )
    Agent._reset_task_runtime(loop)  # type: ignore[arg-type]

    assert source.active_names == ()
    after = source.contribute()
    assert after is not None
    assert "BODY_SENTINEL alpha" not in after.body
    assert "alpha" in after.body  # L0 目录仍在，可重新发现
    assert loop._loaded_tools == set()

    # 需要时仍可重新加载（任务边界只清激活，不丢技能文件）。
    source.activate("alpha")
    reloaded = source.contribute()
    assert reloaded is not None and "BODY_SENTINEL alpha" in reloaded.body


async def test_destructive_requires_confirm_even_in_allow(tmp_path: Path) -> None:
    service = AuthorizationService(
        tmp_path / "authorization.json",
        SystemClock(),
        Policy(mode=PermissionMode.ALLOW),
    )
    rows = [
        ("shell", {"command": "echo hi"}, DangerLevel.EXEC, DecisionKind.ALLOW, False),
        (
            "shell",
            {"command": 'grep -rn "rm -rf" src'},
            DangerLevel.EXEC,
            DecisionKind.ALLOW,
            False,
        ),
        ("shell", {"command": "rm -rf E:/tmp/zzz"}, DangerLevel.EXEC, DecisionKind.ASK, True),
        ("shell", {"command": "del /f /q C:\\x.txt"}, DangerLevel.EXEC, DecisionKind.ASK, True),
        (
            "shell",
            {"command": "czkawka_cli.exe big -d E:\\ -n 20"},
            DangerLevel.EXEC,
            DecisionKind.ALLOW,
            False,
        ),
        (
            "shell",
            {"command": "czkawka_cli.exe dup -d E:\\ -D aen"},
            DangerLevel.EXEC,
            DecisionKind.ASK,
            True,
        ),
        ("filesystem_delete_file", {"path": "x"}, DangerLevel.EXEC, DecisionKind.ASK, True),
        ("filesystem_read_file", {"path": "x"}, DangerLevel.EXEC, DecisionKind.ALLOW, False),
        (
            "everything_search",
            {"params": {"query": "start.bat"}},
            DangerLevel.READ,
            DecisionKind.ALLOW,
            False,
        ),
        ("uninstall_skill", {"name": "x"}, DangerLevel.DESTRUCTIVE, DecisionKind.ASK, True),
    ]
    for tool, args, danger, expect_kind, expect_confirm in rows:
        decision = await service.decide(tool, args, danger, session_id="s")
        assert decision.kind is expect_kind, (tool, args, decision)
        assert decision.must_confirm is expect_confirm, (tool, args, decision)
        if expect_confirm:
            assert decision.risk is not None and str(decision.risk) == "R4"


class _ShellArgs(BaseModel):
    command: str


class _CountingApprover:
    def __init__(self) -> None:
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return ApprovalOutcome(approved=True)


async def test_full_auto_cannot_bypass_destructive_shell(tmp_path: Path) -> None:
    service = AuthorizationService(
        tmp_path / "authorization.json",
        SystemClock(),
        Policy(mode=PermissionMode.ALLOW),
    )
    policy = UnifiedAuthorizationPolicy(
        service, session_id="s", base=Policy(mode=PermissionMode.ALLOW)
    )
    registry = ToolRegistry()
    executed: list[str] = []

    async def handler(_ctx: ToolContext, args: _ShellArgs) -> ToolOutcome:
        executed.append(args.command)
        return ToolOutcome(content="ok")

    registry.register(
        ToolDefinition(
            name="shell",
            description="测试用 shell",
            args_model=_ShellArgs,
            handler=handler,
            danger=DangerLevel.EXEC,
        )
    )
    ctx = ToolContext(session_id="s", turn=1, step=1)

    # 无审批器：全自动也不得静默执行删除命令（fail-closed）。
    blocked = ToolExecutor(
        registry,
        policy,
        approver=None,
        approval_timeout_s=0.2,
        clock=SystemClock(),
        full_auto_no_ask=True,
    )
    blocked.begin_turn(1)
    denied = await blocked.run(
        ToolCallBlock(id="c1", name="shell", arguments={"command": "rm -rf E:/tmp/zzz"}),
        ctx,
    )
    assert denied.execution is ToolExecution.NOT_EXECUTED
    assert executed == []

    # 有审批器：普通查询零弹窗；删除命令逐次确认后执行。
    approver = _CountingApprover()
    allowed = ToolExecutor(
        registry,
        policy,
        approver=approver,
        approval_timeout_s=5.0,
        clock=SystemClock(),
        full_auto_no_ask=True,
    )
    allowed.begin_turn(1)
    read_like = await allowed.run(
        ToolCallBlock(id="c2", name="shell", arguments={"command": "echo hi"}), ctx
    )
    assert not read_like.outcome.is_error and executed == ["echo hi"]
    assert approver.requests == []

    confirmed = await allowed.run(
        ToolCallBlock(id="c3", name="shell", arguments={"command": "rm -rf E:/tmp/zzz"}), ctx
    )
    assert not confirmed.outcome.is_error and executed[-1] == "rm -rf E:/tmp/zzz"
    assert len(approver.requests) == 1 and approver.requests[0].must_confirm
