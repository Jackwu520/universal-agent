"""Policy 与执行环境测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from universal_agent.platform.infrastructure.execution.local import (
    ExecError,
    LocalExecution,
    Workspace,
    truncate_middle,
)
from universal_agent.security.policy.permission import (
    DangerLevel,
    DecisionKind,
    PermissionMode,
    Policy,
    Rule,
)


def test_mode_matrix() -> None:
    cases = [
        (PermissionMode.ALLOW, DangerLevel.DESTRUCTIVE, DecisionKind.ALLOW),
        (PermissionMode.DENY, DangerLevel.READ, DecisionKind.DENY),
        (PermissionMode.READONLY, DangerLevel.READ, DecisionKind.ALLOW),
        (PermissionMode.READONLY, DangerLevel.WRITE, DecisionKind.DENY),
        (PermissionMode.ASK, DangerLevel.READ, DecisionKind.ALLOW),
        (PermissionMode.ASK, DangerLevel.EXEC, DecisionKind.ASK),
    ]
    for mode, danger, expected in cases:
        assert Policy(mode=mode).check("t", {}, danger).kind is expected, (mode, danger)


def test_last_matching_rule_wins() -> None:
    policy = Policy(
        mode=PermissionMode.ASK,
        rules=(
            Rule(tool="shell", decision=DecisionKind.ALLOW, note="先宽"),
            Rule(
                tool="shell",
                argument="command",
                value_pattern="rm *",
                decision=DecisionKind.DENY,
                note="后紧",
            ),
        ),
    )
    assert policy.check("shell", {"command": "ls"}, DangerLevel.EXEC).kind is DecisionKind.ALLOW
    denied = policy.check("shell", {"command": "rm -rf /"}, DangerLevel.EXEC)
    assert denied.kind is DecisionKind.DENY
    assert denied.reason == "后紧"


def test_rule_with_missing_argument_does_not_match() -> None:
    """声明了参数匹配但参数不存在时必须不匹配——宽松匹配会让安全规则在参数缺失时失效。"""
    policy = Policy(
        mode=PermissionMode.ALLOW,
        rules=(
            Rule(tool="*", argument="path", value_pattern="/etc/*", decision=DecisionKind.DENY),
        ),
    )
    assert policy.check("read_file", {}, DangerLevel.READ).kind is DecisionKind.ALLOW
    assert (
        policy.check("read_file", {"path": "/etc/passwd"}, DangerLevel.READ).kind
        is DecisionKind.DENY
    )


def test_wildcard_tool_rule() -> None:
    policy = Policy(
        mode=PermissionMode.ASK,
        rules=(Rule(tool="read_*", decision=DecisionKind.ALLOW),),
    )
    assert policy.check("read_file", {}, DangerLevel.WRITE).kind is DecisionKind.ALLOW


def test_workspace_rejects_escape(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path)
    assert workspace.resolve("a.txt").is_relative_to(tmp_path)
    with pytest.raises(ExecError, match="escapes workspace"):
        workspace.resolve("../outside.txt")


async def test_read_limit_and_truncation(tmp_path: Path) -> None:
    execution = LocalExecution(Workspace(tmp_path))
    target = tmp_path / "big.txt"
    target.write_text("x" * 5000, encoding="utf-8")
    text, truncated = await execution.read_text("big.txt", limit=1000)
    assert truncated is True
    assert "chars omitted" in text


def test_truncate_middle_keeps_tail() -> None:
    text = "HEAD" + "m" * 100 + "TAIL"
    result, truncated = truncate_middle(text, 40)
    assert truncated is True
    assert result.startswith("HEAD")
    assert result.endswith("TAIL")


async def test_glob_and_list(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("", encoding="utf-8")
    execution = LocalExecution(Workspace(tmp_path))
    assert await execution.glob("**/*.py") == ["pkg/a.py"]
    assert "pkg/" in await execution.list_dir(".")
