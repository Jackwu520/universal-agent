"""GAP-P0：权威验收条件 `command_exit_zero` 的校验、核验与安全边界。

安全底线：命令只能来自用户/可信入口设定的权威目标验收（GoalAcceptance）；
模型可提议的入口（task brief / 计划步骤证据）一律 fail-closed，不执行任何命令。
"""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.goal import (
    AcceptanceCondition,
    AcceptanceKind,
    Goal,
    GoalAcceptance,
    GoalPhase,
)
from universal_agent.kernel.ids import new_session_id
from universal_agent.kernel.task import TaskActor
from universal_agent.model.types import TextBlock, ToolResultMessage
from universal_agent.session.events import TurnEndReason
from universal_agent.session.goal import fold_goal
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore
from universal_agent.task import driver
from universal_agent.task.service import UnifiedTaskService
from universal_agent.task.tools.management import _evidence, build_unified_task_tools
from universal_agent.task.verification import evaluate_acceptance
from universal_agent.tool.types import ToolContext

NOW = "2026-12-24T12:00:00+00:00"


def _cmd(script: str) -> str:
    return f'"{sys.executable}" {script}'


def _code(expr: str) -> str:
    return f'"{sys.executable}" -c "{expr}"'


def _cond(command: str, *, path: str = ".", timeout_s: int | None = None) -> AcceptanceCondition:
    return AcceptanceCondition(
        kind=AcceptanceKind.COMMAND_EXIT_ZERO,
        path=path,
        command=command,
        timeout_s=timeout_s,
    )


def _acc(*conditions: AcceptanceCondition) -> GoalAcceptance:
    return GoalAcceptance(conditions=list(conditions), source="user:test", version=1)


# —— 条件校验 ——


def test_command_condition_requires_nonempty_command() -> None:
    with pytest.raises(ValidationError):
        AcceptanceCondition(kind=AcceptanceKind.COMMAND_EXIT_ZERO, path=".")
    with pytest.raises(ValidationError):
        AcceptanceCondition(kind=AcceptanceKind.COMMAND_EXIT_ZERO, path=".", command="   ")


def test_command_condition_rejects_value() -> None:
    with pytest.raises(ValidationError, match="不接受 value"):
        AcceptanceCondition(
            kind=AcceptanceKind.COMMAND_EXIT_ZERO, path=".", command="echo hi", value="0"
        )


def test_command_condition_rejects_out_of_range_timeout() -> None:
    with pytest.raises(ValidationError):
        _cond("echo hi", timeout_s=0)
    with pytest.raises(ValidationError):
        _cond("echo hi", timeout_s=601)
    ok = _cond("echo hi", timeout_s=1)
    assert ok.timeout_s == 1
    default = _cond("echo hi", path=".")
    assert default.timeout_s is None


def test_file_condition_rejects_command_and_old_conditions_still_work() -> None:
    with pytest.raises(ValidationError, match="不接受 command"):
        AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="a.txt", command="echo hi")
    with pytest.raises(ValidationError):
        AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="a.txt", timeout_s=10)

    legacy = AcceptanceCondition(kind=AcceptanceKind.FILE_EQUALS, path="a.txt", value="OK")
    assert legacy.command is None and legacy.timeout_s is None
    dumped = legacy.model_dump(mode="json")
    # 旧文件型条件的 JSON 形状不变（不出现 command / timeout_s 键）。
    assert dumped == {"kind": "file_equals", "path": "a.txt", "value": "OK"}
    command_dump = _cond("echo hi", timeout_s=5).model_dump(mode="json")
    assert command_dump["command"] == "echo hi"
    assert command_dump["timeout_s"] == 5


# —— 核验：allow_commands 默认 fail-closed ——


def test_command_not_executed_when_commands_disallowed(tmp_path: Path) -> None:
    acceptance = _acc(_cond(_code("open('side.txt','w').write('x')")))
    denied = evaluate_acceptance(acceptance, workspace=tmp_path)
    assert not denied.passed
    assert "只允许来自用户设定的权威目标验收" in denied.reason
    assert not (tmp_path / "side.txt").exists(), "禁止入口绝不能执行命令"

    # allow_commands=True 时同一条件确实会执行并写文件（证明上面的没跑不是命令本身无效）。
    allowed = evaluate_acceptance(acceptance, workspace=tmp_path, allow_commands=True)
    assert allowed.passed, allowed.reason
    assert (tmp_path / "side.txt").read_text(encoding="utf-8") == "x"


def test_command_exit_zero_passes_and_label_is_bounded(tmp_path: Path) -> None:
    (tmp_path / "ok.py").write_text("print('ok')\n", encoding="utf-8")
    outcome = evaluate_acceptance(
        _acc(_cond(_cmd("ok.py"))), workspace=tmp_path, allow_commands=True
    )
    assert outcome.passed, outcome.reason
    assert outcome.evidence[0].startswith("acceptance:command_exit_zero:")
    assert len(outcome.evidence[0]) <= 200

    long_command = "echo " + "a" * 200
    bounded = evaluate_acceptance(
        _acc(_cond(long_command)), workspace=tmp_path, allow_commands=True
    )
    assert bounded.passed  # echo 在 cmd/sh 下退出 0
    assert len(bounded.evidence[0]) <= 200
    assert bounded.evidence[0].count("a") <= 80


def test_command_nonzero_reports_exit_code_and_tail(tmp_path: Path) -> None:
    (tmp_path / "fail.py").write_text(
        "import sys\nprint('boom line')\nsys.stderr.write('bad detail\\n')\nsys.exit(3)\n",
        encoding="utf-8",
    )
    outcome = evaluate_acceptance(
        _acc(_cond(_cmd("fail.py"))), workspace=tmp_path, allow_commands=True
    )
    assert not outcome.passed
    assert "退出码 3" in outcome.reason
    assert "bad detail" in outcome.reason
    assert "\n" not in outcome.reason


def test_command_timeout_is_reported(tmp_path: Path) -> None:
    # 子进程再派生一个 sleep(30) 的孙进程并继承输出句柄：只杀 shell 的实现会被
    # 孙进程拖到 30 秒才返回；整树终止必须在超时后很快返回。
    (tmp_path / "slow.py").write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    started = time.monotonic()
    outcome = evaluate_acceptance(
        _acc(_cond(_cmd("slow.py"), timeout_s=1)), workspace=tmp_path, allow_commands=True
    )
    elapsed = time.monotonic() - started
    assert not outcome.passed
    assert "超时" in outcome.reason
    assert elapsed < 10.0, f"超时后未终止整棵进程树，核验耗时 {elapsed:.1f}s"


def test_command_cwd_must_stay_inside_workspace(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "mark.py").write_text(
        "open('here.txt','w').write('ok')\n", encoding="utf-8"
    )
    inside = evaluate_acceptance(
        _acc(_cond(_cmd("mark.py"), path="sub")), workspace=tmp_path, allow_commands=True
    )
    assert inside.passed, inside.reason
    assert (tmp_path / "sub" / "here.txt").exists()

    escaped = evaluate_acceptance(
        _acc(_cond("echo hi", path="../outside")), workspace=tmp_path, allow_commands=True
    )
    assert not escaped.passed
    assert "超出工作区" in escaped.reason

    missing = evaluate_acceptance(
        _acc(_cond("echo hi", path="no-such-dir")), workspace=tmp_path, allow_commands=True
    )
    assert not missing.passed
    assert "工作目录不存在" in missing.reason


def test_command_condition_skips_freshness_check(tmp_path: Path) -> None:
    (tmp_path / "ok.py").write_text("print('ok')\n", encoding="utf-8")
    outcome = evaluate_acceptance(
        _acc(_cond(_cmd("ok.py"))),
        workspace=tmp_path,
        allow_commands=True,
        baseline_snapshot={".": "deadbeef"},
        require_fresh=True,
    )
    assert outcome.passed, outcome.reason
    assert outcome.freshness == "unknown"
    assert "与基线内容一致" not in outcome.reason


# —— driver.verify_completion ——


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
        _goal(goal.acceptance).model_copy(update={"phase": GoalPhase.COMPLETE, "revision": 2}),
        operation="complete",
        turn=1,
        step=1,
    )
    log.step_end(1, 1, finish="tool_calls")
    log.turn_end(1, TurnEndReason.COMPLETED)
    return log


async def test_verify_completion_runs_command_for_user_goal(tmp_path: Path) -> None:
    (tmp_path / "ok.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "fail.py").write_text("import sys\nsys.exit(2)\n", encoding="utf-8")

    async def run(script: str) -> driver.CompletionCheck:
        goal = _goal(_acc(_cond(_cmd(script))))
        log = await _completed_log(tmp_path, goal)
        current = fold_goal(log.events)
        assert current is not None
        return driver.verify_completion(log.events, current, workspace=tmp_path)

    ok = await run("ok.py")
    assert ok.verified, ok.reason
    assert any("command_exit_zero" in item for item in ok.evidence)

    failed = await run("fail.py")
    assert not failed.verified
    assert "退出码 2" in failed.reason


async def test_verify_completion_brief_acceptance_never_executes_commands(
    tmp_path: Path,
) -> None:
    goal = _goal(None)
    log = await _completed_log(tmp_path, goal)
    current = fold_goal(log.events)
    assert current is not None
    brief_conditions = [_cond(_code("open('injected.txt','w').write('x')"))]
    check = driver.verify_completion(
        log.events, current, workspace=tmp_path, acceptance=brief_conditions
    )
    assert not check.verified
    assert "只允许来自用户设定的权威目标验收" in check.reason
    assert not (tmp_path / "injected.txt").exists()


# —— 模型可提议入口：task brief / 计划步骤证据 ——


def test_task_brief_evaluation_does_not_execute_commands(tmp_path: Path) -> None:
    svc = UnifiedTaskService(
        tmp_path / "tasks.json", clock=FrozenClock(datetime(2026, 12, 1, tzinfo=UTC))
    )
    condition = _cond(_code("open('brief_side.txt','w').write('x')"))
    svc.create("t1", "t1", "带命令验收的任务", acceptance=[condition], actor=TaskActor.USER)
    outcome = svc.evaluate_task_verification("t1", workspace=tmp_path)
    assert not outcome.verified
    assert "只允许来自用户设定的权威目标验收" in outcome.reason
    assert not (tmp_path / "brief_side.txt").exists()


def test_task_plan_evidence_rejects_command_exit_zero(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="命令型验收证据"):
        _evidence([{"kind": "command_exit_zero", "path": ".", "command": "echo hi"}])
    # 文件型证据解析保持原样（不削弱既有语义）。
    kept = _evidence([{"kind": "file_exists", "path": "a.txt"}])
    assert len(kept) == 1 and kept[0].kind is AcceptanceKind.FILE_EXISTS

    svc = UnifiedTaskService(
        tmp_path / "tasks.json", clock=FrozenClock(datetime(2026, 12, 1, tzinfo=UTC))
    )
    svc.create("t1", "t1", "任务", acceptance=[], actor=TaskActor.USER, session_id="s1")
    tools = {d.name: d for d in build_unified_task_tools()}
    ctx = ToolContext(session_id="s1", turn=1, step=1, services={"unified_task": svc})

    result = asyncio.run(
        tools["task_plan"].handler(
            ctx,
            tools["task_plan"].args_model(
                task_id="t1",
                action="set",
                mode="lightweight",
                steps=[
                    {
                        "id": "a",
                        "evidence": [
                            {"kind": "command_exit_zero", "path": ".", "command": "echo hi"}
                        ],
                    }
                ],
            ),
        )
    )
    assert result.is_error is True
    assert "模型不能定义命令型验收证据" in result.content
    task = svc.get("t1")
    assert task is not None and task.plan.steps == ()


def test_display_surfaces_render_command_condition_not_as_file_contains() -> None:
    from universal_agent.session.commands import describe
    from universal_agent.task.tools.goal import _render_acceptance

    goal = _goal(_acc(_cond("python -c pass", path="work", timeout_s=30)))
    tool_text = _render_acceptance(goal)
    assert "命令退出码为 0：python -c pass" in tool_text
    assert "cwd work" in tool_text and "超时 30s" in tool_text
    assert "包含" not in tool_text

    cli_text = describe(goal)
    assert "命令退出码为 0 python -c pass" in cli_text
    assert "包含" not in cli_text


def test_brief_proposal_rejects_command_acceptance(tmp_path: Path) -> None:
    """提案入口拒绝命令型验收；文件型提案保持可用（不削弱既有能力）。"""
    from universal_agent.task.service import TaskManagementError

    async def scenario() -> None:
        svc = UnifiedTaskService(
            tmp_path / "tasks.json", clock=FrozenClock(datetime(2026, 12, 1, tzinfo=UTC))
        )
        svc.create(
            "t1",
            "t1",
            "任务",
            acceptance=[AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="a.txt")],
            actor=TaskActor.USER,
        )
        log = await SessionLog.create(
            JsonlStore(tmp_path / "sessions"),
            FrozenClock(datetime(2026, 12, 1, tzinfo=UTC)),
            session_id=new_session_id(),
            cwd=str(tmp_path),
        )
        event = log.user_message("把验收条件改成跑一条命令")
        svc.record_session_events("t1", log.events)
        with pytest.raises(TaskManagementError) as exc:
            svc.propose_brief_change(
                "t1",
                {"acceptance": [{"kind": "command_exit_zero", "path": ".", "command": "echo hi"}]},
                source_event_seq=event.seq,
            )
        assert exc.value.code == "TASK_INVALID_PATCH"
        assert "命令型验收条件不能写入任务书提案" in str(exc.value)

        proposal = svc.propose_brief_change(
            "t1",
            {"acceptance": [{"kind": "file_exists", "path": "b.txt"}]},
            source_event_seq=event.seq,
        )
        assert proposal["patch"]["acceptance"] == [
            {"kind": "file_exists", "path": "b.txt", "value": None}
        ]

    asyncio.run(scenario())
