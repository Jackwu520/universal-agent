"""GAP-P0 收尾：核验器 `command_exit_zero` 的沙箱「跟随开关」。

口径（负责人 2026-12-24 裁决）：
- 默认（`off` / `subagent`）不沙箱，保持本机 shell 执行（跨平台/CI 可用）；
- 只有 `shell_sandbox == "always"`（或未知配置值 fail-closed）时验收命令也经
  `tool/execution/sandbox.py` 的受限令牌 runner 执行；
- 非 Windows / 打包运行时 / 不安全工作区在创建进程前拒绝；runner 初始化失败
  （126 + `SANDBOX_SETUP_FAILED`）判未通过——命令未执行，不降级为裸跑。

单测全部用桩替换真实沙箱启动：`popen_sandboxed` 会改工作区 ACL 并拉起受限令牌
runner，真实冒烟在 `test_shell_sandbox.py` 与仓库外的实机证据里，不放进单测。
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.goal import (
    AcceptanceCondition,
    AcceptanceKind,
    Goal,
    GoalAcceptance,
    GoalPhase,
)
from universal_agent.kernel.ids import new_session_id
from universal_agent.model.types import TextBlock, ToolResultMessage
from universal_agent.session.events import TurnEndReason
from universal_agent.session.goal import fold_goal
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore
from universal_agent.task import driver
from universal_agent.task.verification import (
    _sandbox_enabled,
    evaluate_acceptance,
    shell_sandbox_of,
)
from universal_agent.tool.execution import sandbox

NOW = "2026-12-24T12:00:00+00:00"


def _cmd(script: str) -> str:
    return f'"{sys.executable}" {script}'


def _cond(command: str, *, path: str = ".") -> AcceptanceCondition:
    return AcceptanceCondition(kind=AcceptanceKind.COMMAND_EXIT_ZERO, path=path, command=command)


def _acc(*conditions: AcceptanceCondition) -> GoalAcceptance:
    return GoalAcceptance(conditions=list(conditions), source="user:test", version=1)


class _FakeProc:
    """最小同步进程桩：`wait` 返回给定退出码；可选往 stderr 写初始化失败标记。"""

    def __init__(self, code: int = 0, *, stderr_bytes: bytes = b"") -> None:
        self._code = code
        self._stderr_bytes = stderr_bytes
        self.pid = 4242
        self.waited_timeouts: list[float | None] = []

    def wait(self, timeout: float | None = None) -> int:
        self.waited_timeouts.append(timeout)
        return self._code

    def poll(self) -> int:
        return self._code


def _patch_sandbox_popen(
    monkeypatch: pytest.MonkeyPatch,
    *,
    code: int = 0,
    stderr_bytes: bytes = b"",
) -> tuple[list[dict[str, object]], _FakeProc]:
    """把 `sandbox.shell_cmdline` / `sandbox.popen_sandboxed` 换成记录桩。"""
    captured: list[dict[str, object]] = []
    proc = _FakeProc(code, stderr_bytes=stderr_bytes)

    def _stub_cmdline(command: str) -> str:
        return f"STUB-CMDLINE:{command}"

    def _stub_popen(
        cmdline: str,
        workdir: Path,
        workspace: Path,
        *,
        stdout: Any = None,
        stderr: Any = None,
    ) -> _FakeProc:
        captured.append(
            {
                "cmdline": cmdline,
                "workdir": Path(workdir),
                "workspace": Path(workspace),
                "stdout": stdout,
                "stderr": stderr,
            }
        )
        if stderr_bytes:
            stderr.write(stderr_bytes)
            stderr.flush()
        return proc

    monkeypatch.setattr(sandbox, "shell_cmdline", _stub_cmdline)
    monkeypatch.setattr(sandbox, "popen_sandboxed", _stub_popen)
    # 沙箱启动层整体换成桩：平台/打包/工作区 preflight 由真实入口用例单独覆盖。
    monkeypatch.setattr(sandbox, "preflight_sandbox", lambda _workspace: None)
    return captured, proc


# —— 开关口径 ——


def test_shell_sandbox_of_reads_runtime_settings() -> None:
    assert shell_sandbox_of(SimpleNamespace(settings=SimpleNamespace(shell_sandbox="always"))) == (
        "always"
    )
    assert shell_sandbox_of(
        SimpleNamespace(settings=SimpleNamespace(shell_sandbox="subagent"))
    ) == ("subagent")
    # 缺失 settings / shell_sandbox 属性 / 非字符串 → off（不误开沙箱）
    assert shell_sandbox_of(object()) == "off"
    assert shell_sandbox_of(SimpleNamespace(settings=SimpleNamespace())) == "off"
    assert shell_sandbox_of(SimpleNamespace(settings=SimpleNamespace(shell_sandbox=None))) == "off"


def test_sandbox_enabled_only_for_always_and_unknown_values() -> None:
    assert _sandbox_enabled("off") is False
    assert _sandbox_enabled("subagent") is False
    assert _sandbox_enabled("always") is True
    # 未知配置值（含空串）按开启处理：fail-closed，不能把不明开关当裸跑
    assert _sandbox_enabled("") is True
    assert _sandbox_enabled("bogus") is True


# —— 默认不沙箱 ——


@pytest.mark.parametrize("mode", ["off", "subagent"])
def test_default_modes_do_not_touch_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    (tmp_path / "mark.py").write_text(
        "open('ran.txt', 'w', encoding='utf-8').write('ok')\n", encoding="utf-8"
    )

    def _forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("off/subagent 模式不应调用沙箱启动")

    monkeypatch.setattr(sandbox, "popen_sandboxed", _forbidden)
    outcome = evaluate_acceptance(
        _acc(_cond(_cmd("mark.py"))),
        workspace=tmp_path,
        allow_commands=True,
        shell_sandbox=mode,
    )
    assert outcome.passed, outcome.reason
    assert (tmp_path / "ran.txt").exists()


# —— always：走沙箱 runner ——


def test_always_mode_routes_command_through_sandbox_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "sub").mkdir()
    captured, proc = _patch_sandbox_popen(monkeypatch)
    outcome = evaluate_acceptance(
        _acc(_cond("echo ok", path="sub")),
        workspace=tmp_path,
        allow_commands=True,
        shell_sandbox="always",
    )
    assert outcome.passed, outcome.reason
    assert len(captured) == 1
    call = captured[0]
    assert call["cmdline"] == "STUB-CMDLINE:echo ok"
    assert call["workdir"] == (tmp_path / "sub").resolve()
    assert call["workspace"] == tmp_path.resolve()
    assert hasattr(call["stdout"], "fileno") and hasattr(call["stderr"], "fileno")
    assert proc.waited_timeouts == [120]


def test_always_mode_setup_error_is_fail_closed_without_running_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "mark.py").write_text(
        "open('ran.txt', 'w', encoding='utf-8').write('ok')\n", encoding="utf-8"
    )

    def _raise_setup(*args: object, **kwargs: object) -> object:
        raise sandbox.SandboxSetupError(
            "unsupported_platform", "进程级沙箱仅支持 Windows；当前平台不支持，命令未执行"
        )

    monkeypatch.setattr(sandbox, "shell_cmdline", lambda command: f"STUB:{command}")
    monkeypatch.setattr(sandbox, "popen_sandboxed", _raise_setup)
    outcome = evaluate_acceptance(
        _acc(_cond(_cmd("mark.py"))),
        workspace=tmp_path,
        allow_commands=True,
        shell_sandbox="always",
    )
    assert not outcome.passed
    assert "未在沙箱中执行" in outcome.reason
    assert "unsupported_platform" in outcome.reason
    # 命令绝不能被执行（不能降级为裸跑）
    assert not (tmp_path / "ran.txt").exists()


def test_always_mode_runner_setup_failure_marker_is_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = b"SANDBOX_SETUP_FAILED stage=create_process winerror=5 msg=access denied\n"
    _patch_sandbox_popen(monkeypatch, code=sandbox.SETUP_FAILED_EXIT_CODE, stderr_bytes=marker)
    outcome = evaluate_acceptance(
        _acc(_cond("echo ok")),
        workspace=tmp_path,
        allow_commands=True,
        shell_sandbox="always",
    )
    assert not outcome.passed
    assert "沙箱初始化失败" in outcome.reason
    assert "命令未执行" in outcome.reason


def test_always_mode_normal_nonzero_exit_reports_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_sandbox_popen(monkeypatch, code=3, stderr_bytes=b"boom\n")
    outcome = evaluate_acceptance(
        _acc(_cond("bad-command")),
        workspace=tmp_path,
        allow_commands=True,
        shell_sandbox="always",
    )
    assert not outcome.passed
    assert "退出码 3" in outcome.reason
    assert "沙箱初始化失败" not in outcome.reason


def test_unknown_mode_value_is_fail_closed_to_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured, _ = _patch_sandbox_popen(monkeypatch)
    outcome = evaluate_acceptance(
        _acc(_cond("echo ok")),
        workspace=tmp_path,
        allow_commands=True,
        shell_sandbox="bogus",
    )
    assert outcome.passed, outcome.reason
    assert len(captured) == 1


def test_always_mode_non_windows_real_popen_is_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 不桩 popen_sandboxed：只桩平台判定，验证真实入口在非 Windows 创建进程前拒绝。
    monkeypatch.setattr(sandbox, "is_supported", lambda: False)
    outcome = evaluate_acceptance(
        _acc(_cond("echo ok")),
        workspace=tmp_path,
        allow_commands=True,
        shell_sandbox="always",
    )
    assert not outcome.passed
    assert "未在沙箱中执行" in outcome.reason
    assert "unsupported_platform" in outcome.reason


# —— 透传：verify_completion / assess_task ——


def _goal(acceptance: GoalAcceptance | None = None) -> Goal:
    return Goal(
        id="g1",
        objective="运行验收命令并产出结果",
        max_rounds=3,
        acceptance=acceptance,
        created_at=NOW,
        updated_at=NOW,
    )


async def _completed_log(tmp_path: Path, goal: Goal) -> SessionLog:
    clock = FrozenClock(datetime(2026, 12, 24, 12, 0, tzinfo=UTC))
    log = await SessionLog.create(
        JsonlStore(tmp_path / "sessions"),
        clock,
        session_id=new_session_id(),
        cwd=str(tmp_path),
    )
    log.goal_change(goal, operation="create", turn=0, step=0)
    log.goal_change(driver.begin_round(goal, now=NOW), operation="round_start", turn=0, step=0)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.tool_call("c0", "shell", {"command": "true"}, turn=1, step=1)
    message = ToolResultMessage(tool_call_id="c0", content=[TextBlock(text="ok")], is_error=False)
    log.tool_result(message, code="OK")
    log.goal_change(
        goal.model_copy(update={"phase": GoalPhase.COMPLETE, "revision": 2}),
        operation="complete",
        turn=1,
        step=1,
    )
    log.step_end(1, 1, finish="tool_calls")
    log.turn_end(1, TurnEndReason.COMPLETED)
    return log


def _spy_evaluate(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    real = driver.evaluate_acceptance

    def _spy(acceptance: GoalAcceptance | None, **kwargs: Any) -> Any:
        value = kwargs.get("shell_sandbox", "<missing>")
        seen.append(str(value))
        return real(acceptance, **kwargs)

    monkeypatch.setattr(driver, "evaluate_acceptance", _spy)
    return seen


async def test_verify_completion_forwards_shell_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    goal = _goal(_acc(_cond("echo ok")))
    log = await _completed_log(tmp_path, goal)
    current = fold_goal(log.events)
    assert current is not None
    captured, _ = _patch_sandbox_popen(monkeypatch)
    seen = _spy_evaluate(monkeypatch)

    check = driver.verify_completion(
        log.events, current, workspace=tmp_path, shell_sandbox="always"
    )
    assert check.verified, check.reason
    assert seen == ["always"]
    assert len(captured) == 1

    # 不传时默认 off → 走本机 shell，不碰沙箱
    captured.clear()
    seen.clear()
    check_default = driver.verify_completion(log.events, current, workspace=tmp_path)
    assert check_default.verified, check_default.reason
    assert seen == ["off"]
    assert captured == []


async def test_assess_task_forwards_shell_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    goal = _goal(_acc(_cond("echo ok")))
    log = await _completed_log(tmp_path, goal)
    _patch_sandbox_popen(monkeypatch)
    seen = _spy_evaluate(monkeypatch)

    assessment = driver.assess_task(log.events, workspace=tmp_path, shell_sandbox="always")
    assert assessment.status is driver.TaskStatus.COMPLETE, assessment.reason
    assert seen == ["always"]


# —— sandbox 同步启动入口（不桩 popen_sandboxed，只桩平台判定） ——


def test_runner_argv_contract(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sandbox, "is_supported", lambda: True)
    argv = sandbox._runner_argv("echo hi", tmp_path)
    assert argv[0] == sys.executable
    assert argv[1:3] == ["-I", sandbox.RUNNER]
    assert argv[3:6] == [
        "--workspace",
        os.path.abspath(str(tmp_path)),
        "--",
    ]
    assert argv[6] == "echo hi"


def test_popen_sandboxed_rejects_unsupported_platform(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sandbox, "is_supported", lambda: False)
    with pytest.raises(sandbox.SandboxSetupError) as exc:
        sandbox.popen_sandboxed("echo hi", tmp_path, tmp_path)
    assert exc.value.stage == "unsupported_platform"


def test_popen_sandboxed_rejects_frozen_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sandbox, "is_supported", lambda: True)
    monkeypatch.setattr(sandbox.sys, "frozen", True, raising=False)
    with pytest.raises(sandbox.SandboxSetupError) as exc:
        sandbox.popen_sandboxed("echo hi", tmp_path, tmp_path)
    assert exc.value.stage == "frozen_runtime"


def test_popen_sandboxed_rejects_drive_root_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sandbox, "is_supported", lambda: True)
    with pytest.raises(sandbox.SandboxSetupError) as exc:
        sandbox.popen_sandboxed("echo hi", tmp_path, Path("C:\\"))
    assert exc.value.stage == "unsafe_workspace"


def test_popen_sandboxed_starts_runner_with_temp_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 不真正拉起 runner（会准备 ACL）：桩 Popen 验证参数契约（cwd、临时文件 stdout/stderr）。
    monkeypatch.setattr(sandbox, "is_supported", lambda: True)
    seen: list[dict[str, object]] = []

    class _PopenStub:
        def __init__(self, argv: list[str], **kwargs: object) -> None:
            seen.append({"argv": argv, **kwargs})
            self.pid = 1

    monkeypatch.setattr(subprocess, "Popen", _PopenStub)
    with (
        Path(tmp_path / "out.bin").open("wb") as out_f,
        Path(tmp_path / "err.bin").open("wb") as err_f,
    ):
        sandbox.popen_sandboxed("echo hi", tmp_path, tmp_path, stdout=out_f, stderr=err_f)
        call = seen[0]
        assert call["argv"][0] == sys.executable
        assert call["argv"][1:3] == ["-I", sandbox.RUNNER]
        assert call["cwd"] == str(tmp_path)
        assert call["stdin"] is subprocess.DEVNULL
        assert call["stdout"] is out_f
        assert call["stderr"] is err_f
