"""P0-C 进程级沙箱：配置解析、策略矩阵、fail-closed 与 Windows 冒烟。

这个文件钉住四件事：

1. `UA_SHELL_SANDBOX=off|subagent|always` 的默认值与非法值 fail-fast；
2. `build_shell_tools(sandbox_mode=...)` 在 shell / exec_argv 上的选择矩阵
   （off / subagent / always / 未知值 fail-closed）；
3. 非 Windows 或沙箱初始化失败时**命令绝不裸跑**（`ExecError` / `SandboxSetupError`）；
4. Windows 上真实 runner 的 fail-closed 路径（工作区是文件 → exit 126 + 诊断标记）
   与工作区加固（DACL + Low 标签 + `.ua/sandbox-tmp`）。

注意：本开发机 WorkBuddy 宿主会向所有后代进程注入 DLL，Low 完整性下真实 `cmd.exe`
会以 exit 5 立即退出（见各单测与 E:/ua-tmp/p0c-evidence/sandbox-smoke.log）。
所以这里**不**把"真实 cmd 在沙箱里成功执行"写成自动断言——那在本机会假失败/假通过；
可控的 fail-closed 与策略链路全部自动化，真实命令成功/越界写拒绝由实测证据覆盖。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from universal_agent.bootstrap.default_tools import build_default_tools
from universal_agent.config.settings import Settings
from universal_agent.kernel.errors import ConfigError
from universal_agent.tool.definitions.shell import (
    ExecArgvArgs,
    ShellArgs,
    build_shell_tools,
)
from universal_agent.tool.execution import local as local_module
from universal_agent.tool.execution import process as process_module
from universal_agent.tool.execution import sandbox
from universal_agent.tool.execution.base import ExecResult
from universal_agent.tool.execution.handles import ExecHandle
from universal_agent.tool.execution.local import (
    ExecError,
    LocalExecution,
    Workspace,
)
from universal_agent.tool.execution.sandbox import (
    SandboxSetupError,
    argv_cmdline,
    shell_cmdline,
    workspace_root_error,
)
from universal_agent.tool.execution.shells import (
    ShellEnvironment,
    ShellKind,
)
from universal_agent.tool.types import ToolContext, ToolOutcome

_FAKE_ENV = ShellEnvironment(
    default=ShellKind.CMD,
    default_path="cmd.exe",
    executables={ShellKind.CMD: "cmd.exe"},
)


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    data = tmp_path / ".ua"
    base = Settings(
        workspace=tmp_path,
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
    )
    return base.model_copy(update=overrides) if overrides else base


# --------------------------------------------------------------------------- 1. 配置解析
def test_settings_default_shell_sandbox_is_subagent(tmp_path: Path) -> None:
    assert _settings(tmp_path).shell_sandbox == "subagent"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("off", "off"),
        ("always", "always"),
        ("subagent", "subagent"),
        (" ALWAYS ", "always"),
        ("\tOff\n", "off"),
    ],
)
def test_settings_load_parses_shell_sandbox(tmp_path: Path, raw: str, expected: str) -> None:
    loaded = Settings.load(workspace=tmp_path, env={"UA_SHELL_SANDBOX": raw}, dotenv=False)
    assert loaded.shell_sandbox == expected


def test_settings_load_shell_sandbox_default_when_env_missing(tmp_path: Path) -> None:
    loaded = Settings.load(workspace=tmp_path, env={}, dotenv=False)
    assert loaded.shell_sandbox == "subagent"


@pytest.mark.parametrize("raw", ["maybe", "on", "true", "1", "sub agent"])
def test_settings_invalid_shell_sandbox_raises_config_error(tmp_path: Path, raw: str) -> None:
    with pytest.raises(ConfigError) as exc:
        Settings.load(workspace=tmp_path, env={"UA_SHELL_SANDBOX": raw}, dotenv=False)
    assert "UA_SHELL_SANDBOX" in str(exc.value)
    assert "expected one of" in str(exc.value)


# --------------------------------------------------------------------------- 2. 策略矩阵
class _FakeHandle:
    """只满足 shell 工具前景路径需要的句柄形状。"""

    def __init__(self) -> None:
        self.id = "sh_test0001"
        self.pid = 1234
        self.cwd = "."

    async def wait(self, *, timeout_s: float | None = None, cancel: object = None) -> bool:
        return True

    async def close(self) -> None:
        return None

    async def kill(self) -> None:
        return None

    def result(self) -> ExecResult:
        return ExecResult(exit_code=0, stdout="ok", duration_ms=1)


class _FakeExecution:
    """记录 shell / exec_argv 实际传入的 `sandbox` 实参。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def start(
        self, command: str, *, cwd: str | None = None, sandbox: bool = False
    ) -> _FakeHandle:
        self.calls.append({"kind": "start", "command": command, "cwd": cwd, "sandbox": sandbox})
        return _FakeHandle()

    async def start_argv(
        self, argv: list[str], *, cwd: str | None = None, sandbox: bool = False
    ) -> _FakeHandle:
        self.calls.append(
            {"kind": "start_argv", "argv": list(argv), "cwd": cwd, "sandbox": sandbox}
        )
        return _FakeHandle()


async def _invoke_tool(
    mode: str | None,
    tool_name: str,
    services: dict[str, object],
) -> tuple[_FakeExecution, ToolOutcome]:
    execution = _FakeExecution()
    if mode is None:
        tools = {t.name: t for t in build_shell_tools(execution, shell_env=_FAKE_ENV)}
    else:
        tools = {
            t.name: t for t in build_shell_tools(execution, shell_env=_FAKE_ENV, sandbox_mode=mode)
        }
    tool = tools[tool_name]
    assert tool.handler is not None
    ctx = ToolContext(session_id="s_test", turn=1, step=1, services=services)
    args = (
        ShellArgs(command="echo hi")
        if tool_name == "shell"
        else ExecArgvArgs(argv=["git", "--version"])
    )
    outcome = await tool.handler(ctx, args)
    return execution, outcome


@pytest.mark.parametrize(
    ("mode", "services", "expected"),
    [
        ("off", {}, False),
        ("off", {"is_subagent": True}, False),
        ("subagent", {}, False),
        ("subagent", {"is_subagent": False}, False),
        ("subagent", {"is_subagent": True}, True),
        ("always", {}, True),
        ("always", {"is_subagent": True}, True),
        ("bogus-mode", {}, True),
        ("", {}, True),
    ],
)
async def test_shell_tool_sandbox_matrix(
    mode: str, services: dict[str, object], expected: bool
) -> None:
    execution, outcome = await _invoke_tool(mode, "shell", services)
    assert outcome.is_error is False, outcome.content
    assert len(execution.calls) == 1
    assert execution.calls[0]["sandbox"] is expected


@pytest.mark.parametrize(
    ("mode", "services", "expected"),
    [
        ("off", {"is_subagent": True}, False),
        ("subagent", {}, False),
        ("subagent", {"is_subagent": True}, True),
        ("always", {}, True),
        ("bogus-mode", {}, True),
    ],
)
async def test_exec_argv_tool_sandbox_matrix(
    mode: str, services: dict[str, object], expected: bool
) -> None:
    execution, outcome = await _invoke_tool(mode, "exec_argv", services)
    assert outcome.is_error is False, outcome.content
    assert len(execution.calls) == 1
    assert execution.calls[0]["kind"] == "start_argv"
    assert execution.calls[0]["sandbox"] is expected


async def test_build_shell_tools_defaults_to_off() -> None:
    execution, outcome = await _invoke_tool(None, "shell", {"is_subagent": True})
    assert outcome.is_error is False, outcome.content
    assert execution.calls[0]["sandbox"] is False


# --------------------------------------------------------------------------- 3. 非 Windows / 失败 fail-closed
async def test_non_windows_local_start_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "is_supported", lambda: False)
    execution = LocalExecution(Workspace(tmp_path))
    with pytest.raises(ExecError) as exc:
        await execution.start("echo hi", sandbox=True)
    message = str(exc.value)
    assert "命令未执行" in message
    assert "SANDBOX_SETUP_FAILED" in message
    with pytest.raises(ExecError) as exc2:
        await execution.start_argv(["git", "--version"], sandbox=True)
    assert "命令未执行" in str(exc2.value)


async def test_non_windows_local_run_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "is_supported", lambda: False)
    execution = LocalExecution(Workspace(tmp_path))
    with pytest.raises(ExecError):
        await execution.run("echo hi", sandbox=True)
    with pytest.raises(ExecError):
        await execution.run_argv(["git", "--version"], sandbox=True)


async def test_non_windows_process_spawn_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "is_supported", lambda: False)
    with pytest.raises(SandboxSetupError) as exc:
        await process_module.spawn("echo hi", tmp_path, sandbox_workspace=tmp_path)
    assert exc.value.stage == "unsupported_platform"
    assert "SANDBOX_SETUP_FAILED" in str(exc.value)
    with pytest.raises(SandboxSetupError) as exc2:
        await process_module.spawn_argv(["git", "--version"], tmp_path, sandbox_workspace=tmp_path)
    assert exc2.value.stage == "unsupported_platform"


async def test_local_start_converts_sandbox_setup_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _boom(*_args: object, **_kwargs: object) -> object:
        raise SandboxSetupError("create_process", "simulated failure", 5)

    monkeypatch.setattr(local_module, "spawn", _boom)
    execution = LocalExecution(Workspace(tmp_path))
    with pytest.raises(ExecError) as exc:
        await execution.start("echo hi", sandbox=True)
    assert "命令未执行" in str(exc.value)
    assert "create_process" in str(exc.value)


def test_supported_flag_matches_platform() -> None:
    assert sandbox.SUPPORTED is (os.name == "nt")
    assert sandbox.is_supported() is (os.name == "nt")


class _DoneProc:
    pid = 4242
    returncode = 0
    stdout = None
    stderr = None

    async def wait(self) -> int:
        return 0


async def test_local_start_passes_workspace_root_and_marks_sandboxed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[tuple[str, Path, Path | None]] = []

    async def _fake_spawn(
        command: str, workdir: Path, *, sandbox_workspace: Path | None = None
    ) -> _DoneProc:
        captured.append((command, workdir, sandbox_workspace))
        return _DoneProc()

    monkeypatch.setattr(local_module, "spawn", _fake_spawn)
    execution = LocalExecution(Workspace(tmp_path))
    expected_root = execution.workspace.root
    handle = await execution.start("echo hi", sandbox=True)
    assert captured[-1][2] == expected_root
    assert handle.sandboxed is True
    await handle.close()
    handle2 = await execution.start("echo hi")
    assert captured[-1][2] is None
    assert handle2.sandboxed is False
    await handle2.close()


async def test_local_start_argv_passes_workspace_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[Path | None] = []

    async def _fake_spawn_argv(
        argv: list[str], workdir: Path, *, sandbox_workspace: Path | None = None
    ) -> _DoneProc:
        captured.append(sandbox_workspace)
        return _DoneProc()

    monkeypatch.setattr(local_module, "spawn_argv", _fake_spawn_argv)
    execution = LocalExecution(Workspace(tmp_path))
    expected_root = execution.workspace.root
    handle = await execution.start_argv(["echo", "hi"], sandbox=True)
    assert captured == [expected_root]
    assert handle.sandboxed is True
    await handle.close()


# --------------------------------------------------------------------------- 4. 纯函数 / CLI 用法
def test_shell_cmdline_uses_comspec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ComSpec", r"C:\Windows\System32\cmd.exe")
    assert shell_cmdline("echo hi") == 'C:\\Windows\\System32\\cmd.exe /c "echo hi"'


def test_shell_cmdline_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ComSpec", raising=False)
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    expected = os.path.join(r"C:\Windows", "System32", "cmd.exe") + ' /c "echo hi"'
    assert shell_cmdline("echo hi") == expected
    monkeypatch.delenv("SystemRoot", raising=False)
    with pytest.raises(SandboxSetupError) as exc:
        shell_cmdline("echo hi")
    assert exc.value.stage == "shell_cmdline"


def test_argv_cmdline_matches_list2cmdline() -> None:
    argv = [r"C:\Program Files\Python\python.exe", "-c", 'print("hi there")', "中文 参数"]
    assert argv_cmdline(argv) == subprocess.list2cmdline(argv)


def test_workspace_root_error_rejects_drive_roots() -> None:
    for raw in ("C:\\", "C:/", "d:\\", " C:\\\\ "):
        assert workspace_root_error(raw) is not None, raw


def test_workspace_root_error_allows_normal_workspace(tmp_path: Path) -> None:
    assert workspace_root_error(tmp_path / "ws") is None


def test_child_cwd_keeps_workspace_subdir(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    sub = ws / "sub" / "deep"
    sub.mkdir(parents=True)
    assert sandbox.child_cwd(ws, sub) == os.path.abspath(sub)
    assert sandbox.child_cwd(ws, ws) == os.path.abspath(ws)


def test_child_cwd_falls_back_to_workspace_root_outside(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    outside = tmp_path / "other"
    ws.mkdir()
    outside.mkdir()
    assert sandbox.child_cwd(ws, outside) == os.path.abspath(ws)
    # 前缀相似但不是子目录（ws-evil）不能误判为工作区内。
    sibling = tmp_path / "ws-evil"
    sibling.mkdir()
    assert sandbox.child_cwd(ws, sibling) == os.path.abspath(ws)
    assert sandbox.child_cwd(ws, None) == os.path.abspath(ws)


async def test_frozen_runtime_fails_closed_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "is_supported", lambda: True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    with pytest.raises(SandboxSetupError) as exc:
        await process_module.spawn("echo hi", tmp_path, sandbox_workspace=tmp_path)
    assert exc.value.stage == "frozen_runtime"
    assert "命令未执行" in str(exc.value)


@pytest.mark.skipif(os.name != "nt", reason="Windows 系统/用户目录判据")
def test_workspace_root_error_rejects_protected_dirs_and_ancestors() -> None:
    system_root = Path(os.environ["SystemRoot"])
    user_profile = Path(os.environ["USERPROFILE"])
    assert workspace_root_error(system_root) is not None
    assert workspace_root_error(system_root.parent) is not None
    assert workspace_root_error(user_profile) is not None
    assert workspace_root_error(user_profile.parent) is not None
    # 受保护目录的**后代**允许（临时工作区就在用户目录之下）。
    assert workspace_root_error(user_profile / "ua-ws-probe") is None


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--workspace"],
        ["--workspace", "X"],
        ["--workspace", "X", "--"],
        ["--workspace", "X", "echo", "hi"],
        ["--unknown"],
    ],
)
def test_cli_usage_fail_closed(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    code = sandbox.main(argv)
    captured = capsys.readouterr()
    assert code == 126
    assert "SANDBOX_SETUP_FAILED" in captured.err
    assert "stage=usage" in captured.err


def test_cli_unsupported_platform_fail_closed_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sandbox, "is_supported", lambda: False)
    ws = tmp_path / "never-created"
    code = sandbox.main(["--workspace", str(ws), "--", "echo hi"])
    captured = capsys.readouterr()
    assert code == 126
    assert "SANDBOX_SETUP_FAILED" in captured.err
    assert "stage=unsupported_platform" in captured.err
    assert not ws.exists()


# --------------------------------------------------------------------------- 5. 句柄诊断
class _FakeProc:
    def __init__(self, exit_code: int) -> None:
        self.pid = 4321
        self.stdout = None
        self.stderr = None
        self._exit_code = exit_code

    async def wait(self) -> int:
        return self._exit_code


async def _make_handle(exit_code: int, *, sandboxed: bool) -> ExecHandle:
    handle = ExecHandle("cmd.exe /c echo hi", ".", _FakeProc(exit_code), sandboxed=sandboxed)
    await asyncio.wait_for(handle._done.wait(), timeout=2)
    return handle


async def test_sandboxed_exit5_gets_sandbox_specific_hint() -> None:
    result = (await _make_handle(5, sandboxed=True)).result()
    assert result.exit_code == 5
    assert "沙箱" in result.stderr
    assert "UA_SHELL_SANDBOX" in result.stderr
    assert "重启程序" not in result.stderr


async def test_sandboxed_other_exit_codes_are_not_rewritten() -> None:
    result = (await _make_handle(1, sandboxed=True)).result()
    assert result.exit_code == 1
    assert result.stderr == ""


# --------------------------------------------------------------------------- 6. Windows 冒烟（宿主无关路径）
@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_windows_prepare_workspace_hardens_dir_and_creates_tmp(tmp_path: Path) -> None:
    ws = tmp_path / "sandbox-ws"
    sid = sandbox.prepare_workspace(str(ws))
    assert sid.startswith("S-1-5-21-")
    assert sid == sandbox.workspace_restrict_sid(str(ws))
    assert (ws / ".ua" / "sandbox-tmp").is_dir()
    user_sid = sandbox.current_user_sid()
    assert user_sid.startswith("S-1-5-")


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
async def test_windows_runner_fail_closed_when_workspace_is_file(
    tmp_path: Path,
) -> None:
    bad_workspace = tmp_path / "not-a-directory.txt"
    bad_workspace.write_text("x", encoding="utf-8")
    proc = await sandbox.spawn_sandboxed("echo hi", tmp_path, bad_workspace)
    out, err = await proc.communicate()
    assert out == b""
    assert proc.returncode == 126
    text = err.decode("utf-8", "replace")
    assert "SANDBOX_SETUP_FAILED" in text
    assert "stage=" in text


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
async def test_windows_drive_root_workspace_rejected_before_launch(
    tmp_path: Path,
) -> None:
    # 直接经 process 层验证盘符根保护：即使命令字符串无害，也不应在 C:\ 上准备 ACL。
    with pytest.raises(SandboxSetupError) as exc:
        await process_module.spawn("echo hi", tmp_path, sandbox_workspace=Path("C:\\"))
    assert exc.value.stage == "unsafe_workspace"


# --------------------------------------------------------------------------- 7. 装配透传
async def test_build_default_tools_defaults_shell_sandbox_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[Path | None] = []

    async def _fake_spawn(
        command: str, workdir: Path, *, sandbox_workspace: Path | None = None
    ) -> _DoneProc:
        captured.append(sandbox_workspace)
        return _DoneProc()

    monkeypatch.setattr(local_module, "spawn", _fake_spawn)
    execution = LocalExecution(Workspace(tmp_path))
    tools = {t.name: t for t in build_default_tools(execution)}
    shell_tool = tools["shell"]
    assert shell_tool.handler is not None
    ctx = ToolContext(session_id="s_test", turn=1, step=1, services={"is_subagent": True})
    outcome = await shell_tool.handler(ctx, ShellArgs(command="echo hi"))
    assert outcome.is_error is False, outcome.content
    assert captured == [None]


async def test_build_default_tools_forwards_shell_sandbox_always(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[Path | None] = []

    async def _fake_spawn(
        command: str, workdir: Path, *, sandbox_workspace: Path | None = None
    ) -> _DoneProc:
        captured.append(sandbox_workspace)
        return _DoneProc()

    monkeypatch.setattr(local_module, "spawn", _fake_spawn)
    execution = LocalExecution(Workspace(tmp_path))
    expected_root = execution.workspace.root
    tools = {t.name: t for t in build_default_tools(execution, shell_sandbox="always")}
    shell_tool = tools["shell"]
    assert shell_tool.handler is not None
    ctx = ToolContext(session_id="s_test", turn=1, step=1, services={})
    outcome = await shell_tool.handler(ctx, ShellArgs(command="echo hi"))
    assert outcome.is_error is False, outcome.content
    assert captured == [expected_root]
