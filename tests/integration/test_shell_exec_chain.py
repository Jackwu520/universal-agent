"""Shell 执行链改造（审计 §12 M1～M4）的针对性验证。

刻意不跑全量：只覆盖本次改动的每条路径——结构化 argv、显式解释器、动态描述、
glob 分组统计、退出码分类、权限拒绝与取消。文件工具与 shell 的既有行为由
`test_tools.py` 守着，这里不重复。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from universal_agent.bootstrap.application import build_default_tools
from universal_agent.kernel.cancel import (
    CancelCause,
    Cancelled,
    CancelToken,
)
from universal_agent.kernel.clock import SystemClock
from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.types import ToolCallBlock
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    DecisionKind,
    PermissionMode,
    Policy,
    Rule,
)
from universal_agent.tool.definitions.shell import (
    _blocked_hint,
    _shell_syntax_note,
)
from universal_agent.tool.execution.base import ExecResult
from universal_agent.tool.execution.local import (
    LocalExecution,
    Workspace,
)
from universal_agent.tool.execution.shells import (
    ShellEnvironment,
    ShellKind,
    detect_shell_environment,
)
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import ToolRegistry
from universal_agent.tool.types import ToolContext


class ScriptedApprover:
    def __init__(self, *outcomes: ApprovalOutcome) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return self._outcomes.pop(0)


def build(
    tmp_path: Path,
    *,
    mode: PermissionMode = PermissionMode.ALLOW,
    rules: tuple[Rule, ...] = (),
    approver: ScriptedApprover | None = None,
) -> ToolExecutor:
    execution = LocalExecution(Workspace(tmp_path))
    registry = ToolRegistry()
    registry.extend(build_default_tools(execution))
    return ToolExecutor(
        registry,
        Policy(mode=mode, rules=rules),
        approver=approver,
        clock=SystemClock(),
    )


def call(name: str, **arguments: object) -> ToolCallBlock:
    return ToolCallBlock(id=f"c_{name}", name=name, arguments=dict(arguments))


def ctx(cancel: CancelToken | None = None) -> ToolContext:
    return ToolContext(session_id="s_test", turn=1, step=1, cancel=cancel)


# —— M1：结构化 argv ——


async def test_exec_argv_runs_python_with_plain_arguments(tmp_path: Path) -> None:
    executor = build(tmp_path)
    run = await executor.run(
        call("exec_argv", argv=[sys.executable, "-c", "import sys; print(sys.argv[1])", "plain"]),
        ctx(),
    )
    assert run.outcome.is_error is False, run.outcome.content
    assert "plain" in run.outcome.content


async def test_exec_argv_preserves_spaces_and_chinese_in_arguments(tmp_path: Path) -> None:
    """失败案例 B 的正解：含空格与中文的参数作为独立 argv 项，不经过任何 shell。"""
    executor = build(tmp_path)
    argument = "目录 带空格 and space"
    run = await executor.run(
        call(
            "exec_argv",
            argv=[sys.executable, "-c", "import sys; print(repr(sys.argv[1]))", argument],
        ),
        ctx(),
    )
    assert run.outcome.is_error is False, run.outcome.content
    assert argument in run.outcome.content


async def test_exec_argv_runs_git(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")
    executor = build(tmp_path)
    run = await executor.run(call("exec_argv", argv=["git", "--version"]), ctx())
    assert run.outcome.is_error is False, run.outcome.content
    assert "git version" in run.outcome.content


async def test_exec_argv_cwd_is_workspace_confined(tmp_path: Path) -> None:
    executor = build(tmp_path)
    run = await executor.run(
        call("exec_argv", argv=[sys.executable, "-c", "import os; print(os.getcwd())"], cwd=".."),
        ctx(),
    )
    assert run.outcome.is_error is True
    assert "escapes workspace" in run.outcome.content


# —— M1：与后台句柄共用生命周期 ——


async def test_exec_argv_background_then_poll_and_kill(tmp_path: Path) -> None:
    executor = build(tmp_path)
    started = await executor.run(
        call(
            "exec_argv",
            argv=[sys.executable, "-u", "-c", "import time; print('tick'); time.sleep(30)"],
            timeout_s=0.5,
        ),
        ctx(),
    )
    job_id = (
        started.outcome.value.get("job_id") if isinstance(started.outcome.value, dict) else None
    )
    assert job_id, started.outcome.content
    polled = await executor.run(call("shell_output", job_id=job_id), ctx())
    assert "tick" in polled.outcome.content
    killed = await executor.run(call("shell_kill", job_id=job_id), ctx())
    assert killed.outcome.is_error is False


async def test_exec_argv_cancel_cleans_up_process(tmp_path: Path) -> None:
    executor = build(tmp_path)
    cancel = CancelToken()
    task = asyncio.create_task(
        executor.run(
            call("exec_argv", argv=[sys.executable, "-c", "import time; time.sleep(30)"]),
            ctx(cancel),
        )
    )
    await asyncio.sleep(0.4)
    cancel.cancel(CancelCause.USER)
    with pytest.raises(Cancelled):
        await task


# —— M2：显式解释器与动态工具描述 ——


def _bash_probe() -> subprocess.CompletedProcess[bytes]:
    """探测 PATH 上的 bash 是否真的可用（同步阻塞，供 to_thread 调用）。"""
    return subprocess.run(["bash", "-c", "echo probe_ok"], capture_output=True, timeout=30)


async def test_explicit_bash_expands_variables_without_cmd_nesting(tmp_path: Path) -> None:
    if shutil.which("bash") is None:
        pytest.skip("bash not on PATH")
    # PATH 上的 bash 可能是 WSL 入口（System32\bash.exe）：受控环境会拦截 wsl.exe，
    # 得到退出码 1 + 乱码 stderr——"在 PATH"不等于"可用"。先探测真可执行性，
    # 环境不可用就跳过，不把环境拦截误判成产品缺陷。
    probe = await asyncio.to_thread(_bash_probe)
    if probe.returncode != 0 or b"probe_ok" not in probe.stdout:
        pytest.skip("bash on PATH is not runnable (e.g. WSL stub blocked by policy)")
    executor = build(tmp_path)
    run = await executor.run(
        call("shell", command="X=ua_test_value; echo $X", shell="bash"),
        ctx(),
    )
    assert run.outcome.is_error is False, run.outcome.content
    assert "ua_test_value" in run.outcome.content


async def test_explicit_cmd_still_works(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("cmd is Windows only")
    executor = build(tmp_path)
    run = await executor.run(call("shell", command="echo ua_cmd_ok", shell="cmd"), ctx())
    assert run.outcome.is_error is False, run.outcome.content
    assert "ua_cmd_ok" in run.outcome.content


async def test_explicit_powershell_uses_own_syntax(tmp_path: Path) -> None:
    if shutil.which("powershell") is None and shutil.which("pwsh") is None:
        pytest.skip("PowerShell not on PATH")
    executor = build(tmp_path)
    run = await executor.run(
        call("shell", command="Write-Output ua_ps_ok", shell="powershell"),
        ctx(),
    )
    assert run.outcome.is_error is False, run.outcome.content
    assert "ua_ps_ok" in run.outcome.content


async def test_unavailable_interpreter_reports_available_names(tmp_path: Path) -> None:
    fake_env = ShellEnvironment(
        default=ShellKind.CMD,
        default_path="cmd.exe",
        executables={ShellKind.CMD: "cmd.exe"},
    )
    execution = LocalExecution(Workspace(tmp_path))
    registry = ToolRegistry()
    registry.extend(build_default_tools(execution, shell_env=fake_env))
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=SystemClock())
    run = await executor.run(call("shell", command="echo x", shell="bash"), ctx())
    assert run.outcome.is_error is True
    assert "not available" in run.outcome.content
    assert "cmd" in run.outcome.content


def test_shell_description_is_built_from_detected_environment() -> None:
    actual = detect_shell_environment()
    note = _shell_syntax_note(actual)
    assert actual.default_path in note
    assert "exec_argv" in note
    # 描述里列出的解释器必须与实际探测结果一致，不能是 os.name 的硬编码猜测。
    for kind in actual.executables:
        assert kind.value in note


async def test_auto_shell_call_is_backward_compatible(tmp_path: Path) -> None:
    executor = build(tmp_path)
    run = await executor.run(call("shell", command="echo ua_auto_ok"), ctx())
    assert run.outcome.is_error is False, run.outcome.content
    assert "ua_auto_ok" in run.outcome.content


# —— M3：glob 分组统计 ——


async def test_glob_group_by_dir_counts_files_per_directory(tmp_path: Path) -> None:
    for directory, count in (("a", 3), ("b", 1), ("a/nested", 2)):
        target = tmp_path / directory
        target.mkdir(parents=True, exist_ok=True)
        for i in range(count):
            (target / f"f{i}.py").write_text("x", encoding="utf-8")
    executor = build(tmp_path)
    run = await executor.run(call("glob", pattern="**/*.py", group_by_dir=True), ctx())
    assert run.outcome.is_error is False, run.outcome.content
    groups = run.outcome.value["groups"]
    assert groups == {"a": 3, "a/nested": 2, "b": 1}
    assert "合计 6 个匹配" in run.outcome.content


async def test_glob_default_still_lists_paths(tmp_path: Path) -> None:
    (tmp_path / "x.py").write_text("x", encoding="utf-8")
    executor = build(tmp_path)
    run = await executor.run(call("glob", pattern="**/*.py"), ctx())
    assert run.outcome.is_error is False
    assert "x.py" in run.outcome.content


# —— M4：退出码分类 ——


def test_blocked_hint_ignores_windows_ntstatus_and_posix_signals() -> None:
    # 0xC0000409 = 3221226505：javapath shim fast-fail 的真实退出码。
    assert _blocked_hint(ExecResult(exit_code=3221226505, duration_ms=140)) == []
    assert _blocked_hint(ExecResult(exit_code=0xC0000005, duration_ms=90)) == []
    # POSIX：Python 用负数表示信号，shell 用 128+n。
    assert _blocked_hint(ExecResult(exit_code=-11, duration_ms=90)) == []
    assert _blocked_hint(ExecResult(exit_code=139, duration_ms=90)) == []


def test_blocked_hint_still_flags_genuine_launch_denial() -> None:
    hint = _blocked_hint(ExecResult(exit_code=5, duration_ms=41))
    assert hint and "子进程没有被允许启动" in "\n".join(hint)


# —— M1/M2：权限与审批统一走既有链路 ——


async def test_exec_argv_is_denied_by_policy(tmp_path: Path) -> None:
    executor = build(
        tmp_path, rules=(Rule(tool="exec_argv", decision=DecisionKind.DENY, note="不许执行"),)
    )
    run = await executor.run(call("exec_argv", argv=[sys.executable, "--version"]), ctx())
    assert run.outcome.code == ErrorCode.TOOL_DENIED
    assert "不许执行" in run.outcome.content


async def test_explicit_shell_uses_same_permission_tool_name(tmp_path: Path) -> None:
    executor = build(tmp_path, rules=(Rule(tool="shell", decision=DecisionKind.DENY),))
    run = await executor.run(call("shell", command="echo hi", shell="bash"), ctx())
    assert run.outcome.code == ErrorCode.TOOL_DENIED


async def test_exec_argv_goes_through_approval(tmp_path: Path) -> None:
    approver = ScriptedApprover(ApprovalOutcome(approved=True))
    executor = build(tmp_path, mode=PermissionMode.ASK, approver=approver)
    run = await executor.run(call("exec_argv", argv=[sys.executable, "--version"]), ctx())
    assert run.outcome.is_error is False, run.outcome.content
    assert len(approver.requests) == 1
    assert approver.requests[0].tool == "exec_argv"


async def test_exec_argv_fails_closed_without_approver(tmp_path: Path) -> None:
    executor = build(tmp_path, mode=PermissionMode.ASK)
    run = await executor.run(call("exec_argv", argv=[sys.executable, "--version"]), ctx())
    assert run.outcome.code == ErrorCode.TOOL_DENIED


async def test_exec_argv_honors_background_unattended_guard(tmp_path: Path) -> None:
    """后台轮次里 EXEC 工具必须逐次确认，exec_argv 不能成为绕开守卫的后门。"""
    execution = LocalExecution(Workspace(tmp_path))
    registry = ToolRegistry()
    registry.extend(build_default_tools(execution))
    approver = ScriptedApprover(ApprovalOutcome(approved=False))
    executor = ToolExecutor(
        registry,
        Policy(mode=PermissionMode.ALLOW),
        approver=approver,
        unattended_exec_guard=True,
        clock=SystemClock(),
    )
    run = await executor.run(call("exec_argv", argv=[sys.executable, "--version"]), ctx())
    assert run.outcome.code == ErrorCode.TOOL_DENIED
    assert len(approver.requests) == 1
    assert approver.requests[0].must_confirm is True


async def test_exec_argv_honors_validity_guard(tmp_path: Path) -> None:
    """撤权复核对新工具同样生效：守卫拒绝时进程根本不启动。"""
    execution = LocalExecution(Workspace(tmp_path))
    registry = ToolRegistry()
    registry.extend(build_default_tools(execution))
    executor = ToolExecutor(
        registry,
        Policy(mode=PermissionMode.ALLOW),
        validity_guard=lambda _ctx, _name: "授权已撤销",
        clock=SystemClock(),
    )
    run = await executor.run(call("exec_argv", argv=[sys.executable, "--version"]), ctx())
    assert run.outcome.is_error is True
    assert "授权已撤销" in run.outcome.content
