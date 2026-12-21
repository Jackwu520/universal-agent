"""持续任务驱动纯逻辑（agent/runtime/task/driver.py）的契约测试。

这里不跑 Agent、不碰 HTTP：只把事件流摆成各种相位，验证"下一步该做什么"的判定。
真正写日志、跑 turn 的装配由 integration/e2e 的驱动测试覆盖。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from universal_agent.agent.context.session.events import TurnEndReason
from universal_agent.agent.context.session.goal import SessionGoalService, fold_goal
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.repair import (
    TOOL_NOT_STARTED,
    TOOL_OUTCOME_UNKNOWN,
    repair,
)
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.contracts.types import TextBlock, ToolResultMessage
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.goal import (
    AcceptanceCondition,
    AcceptanceKind,
    Goal,
    GoalAcceptance,
    GoalAction,
    GoalError,
    GoalPhase,
    GoalVerification,
    VerificationSource,
    VerificationState,
)
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.runtime.task import driver

NOW = "2026-12-03T12:00:00+00:00"


def _goal(
    objective: str = "整理三份材料",
    *,
    phase: GoalPhase = GoalPhase.ACTIVE,
    max_rounds: int = 3,
    rounds_started: int = 0,
    revision: int = 1,
    blocker: str | None = None,
    verification: GoalVerification | None = None,
    acceptance: GoalAcceptance | None = None,
) -> Goal:
    return Goal(
        id="g1",
        objective=objective,
        phase=phase,
        revision=revision,
        rounds_started=rounds_started,
        max_rounds=max_rounds,
        blocker=blocker,
        verification=verification,
        acceptance=acceptance,
        created_at=NOW,
        updated_at=NOW,
    )


def _acceptance(*conditions: AcceptanceCondition) -> GoalAcceptance:
    return GoalAcceptance(conditions=list(conditions), source="test", version=1)


async def _new_log(tmp_path: Path) -> SessionLog:
    clock = FrozenClock(datetime(2026, 12, 3, 12, 0, tzinfo=UTC))
    store = JsonlStore(tmp_path / "sessions")
    return await SessionLog.create(store, clock, session_id=new_session_id(), cwd=str(tmp_path))


def _tool_result(log: SessionLog, call_id: str, text: str, *, code: str | None = None) -> None:
    message = ToolResultMessage(
        tool_call_id=call_id,
        content=[TextBlock(text=text)],
        is_error=code is not None and code != "OK",
    )
    log.tool_result(message, code=code)


def _seed_round(log: SessionLog, goal: Goal, *, turn: int = 1) -> int:
    """从 active 目标开一轮：返回 round_start 事件的 seq。"""
    next_goal = driver.begin_round(goal, now=NOW)
    event = log.goal_change(next_goal, operation="round_start", turn=log.last_turn(), step=0)
    return event.seq


# —— assess_task ——


async def test_no_goal_is_not_drivable(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    assessment = driver.assess_task(log.events)
    assert assessment.status is driver.TaskStatus.NO_GOAL
    assert not assessment.drivable


async def test_active_goal_is_drivable_and_reports_round(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    _goal_event = log.goal_change(_goal(max_rounds=6), operation="create", turn=0, step=0)
    assessment = driver.assess_task(log.events)
    assert assessment.status is driver.TaskStatus.ACTIVE
    assert assessment.drivable
    assert assessment.goal_id == "g1"
    assert assessment.round_no == 0
    assert assessment.max_rounds == 6


async def test_paused_blocked_complete_are_not_drivable(tmp_path: Path) -> None:
    for phase, blocker in (
        (GoalPhase.PAUSED, None),
        (GoalPhase.BLOCKED, "缺少凭据"),
        (GoalPhase.COMPLETE, None),
    ):
        log = await _new_log(tmp_path / phase.value)
        # COMPLETE 需要已持久化的核验通过才能判为 COMPLETE（未核验的完成声明是 UNVERIFIED）
        verification = (
            GoalVerification(
                state=VerificationState.VERIFIED,
                reason="已核验",
                source=VerificationSource.PROGRAM,
            )
            if phase is GoalPhase.COMPLETE
            else None
        )
        if phase is GoalPhase.COMPLETE:
            log.goal_change(_goal(), operation="create", turn=0, step=0)
            log.goal_change(
                _goal(phase=phase, blocker=blocker, verification=verification),
                operation="complete",
                turn=0,
                step=0,
            )
        else:
            log.goal_change(
                _goal(phase=phase, blocker=blocker, verification=verification),
                operation="create",
                turn=0,
                step=0,
            )
        assessment = driver.assess_task(log.events)
        assert not assessment.drivable
        assert (
            assessment.status
            is {
                GoalPhase.PAUSED: driver.TaskStatus.PAUSED,
                GoalPhase.BLOCKED: driver.TaskStatus.BLOCKED,
                GoalPhase.COMPLETE: driver.TaskStatus.COMPLETE,
            }[phase]
        )
        if phase is GoalPhase.BLOCKED:
            assert assessment.reason == "缺少凭据"


async def test_open_turn_needs_repair_before_driving(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    log.goal_change(_goal(), operation="create", turn=0, step=0)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    assessment = driver.assess_task(log.events)
    assert assessment.status is driver.TaskStatus.NEEDS_REPAIR
    assert assessment.drivable


async def test_round_budget_exhausted_is_not_drivable(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    log.goal_change(_goal(max_rounds=2, rounds_started=2), operation="create", turn=0, step=0)
    assessment = driver.assess_task(log.events)
    assert assessment.status is driver.TaskStatus.EXHAUSTED
    assert not assessment.drivable
    assert "最大轮次上限" in (assessment.reason or "")


# —— begin_round ——


def test_begin_round_increments_rounds_and_revision() -> None:
    goal = _goal(max_rounds=3, rounds_started=0, revision=1)
    nxt = driver.begin_round(goal, now=NOW)
    assert nxt.rounds_started == 1
    assert nxt.revision == 2
    assert nxt.updated_at == NOW
    assert nxt.phase is GoalPhase.ACTIVE


def test_begin_round_rejects_exhausted_or_non_active() -> None:
    with pytest.raises(GoalError):
        driver.begin_round(_goal(max_rounds=1, rounds_started=1), now=NOW)
    with pytest.raises(GoalError):
        driver.begin_round(_goal(phase=GoalPhase.PAUSED), now=NOW)


# —— verify_completion ——


async def test_completion_verified_only_in_completed_turn(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    acceptance = _acceptance(AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="a.txt"))
    goal = _goal(acceptance=acceptance)
    log.goal_change(goal, operation="create", turn=0, step=0)
    _seed_round(log, goal)
    (tmp_path / "a.txt").write_text("content", encoding="utf-8")
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.tool_call("c0", "read_file", {"path": "a.txt"}, turn=1, step=1)
    _tool_result(log, "c0", "content", code="OK")
    log.goal_change(
        _goal(phase=GoalPhase.COMPLETE, revision=2, rounds_started=1, acceptance=acceptance),
        operation="complete",
        turn=1,
        step=1,
    )
    log.step_end(1, 1, finish="tool_calls")
    log.turn_end(1, TurnEndReason.COMPLETED)
    current = fold_goal(log.events)
    assert current is not None
    check = driver.verify_completion(log.events, current, workspace=tmp_path)
    assert check.verified
    assert "turn 1" in check.reason
    assert "权威验收条件" in check.reason


async def test_completion_in_failed_turn_is_not_verified(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.goal_change(
        _goal(phase=GoalPhase.COMPLETE, revision=2), operation="complete", turn=1, step=1
    )
    log.turn_end(1, TurnEndReason.ERROR)
    current = Goal.model_validate(
        {"id": "g1", "objective": "整理三份材料", "phase": "complete", "revision": 2}
    )
    check = driver.verify_completion(log.events, current)
    assert not check.verified
    assert "error" in check.reason


async def test_completion_in_other_task_turn_is_not_verified(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    log.turn_start(1, task_id="g-other", trigger="user")
    log.goal_change(
        _goal(phase=GoalPhase.COMPLETE, revision=2), operation="complete", turn=1, step=1
    )
    log.turn_end(1, TurnEndReason.COMPLETED)
    current = Goal.model_validate(
        {"id": "g1", "objective": "整理三份材料", "phase": "complete", "revision": 2}
    )
    check = driver.verify_completion(log.events, current)
    assert not check.verified
    assert "g-other" in check.reason


# —— decide_after_round ——


async def test_round_completing_goal_is_accepted_with_notice(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    acceptance = _acceptance(
        AcceptanceCondition(kind=AcceptanceKind.FILE_EQUALS, path="result.txt", value="OK")
    )
    goal = _goal(acceptance=acceptance)
    log.goal_change(goal, operation="create", turn=0, step=0)
    seq = _seed_round(log, goal)
    (tmp_path / "result.txt").write_text("OK", encoding="utf-8")
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.tool_call("c0", "read_file", {"path": "a.txt"}, turn=1, step=1)
    _tool_result(log, "c0", "content", code="OK")
    log.tool_call("c1", "update_goal", {"action": "complete", "revision": 2}, turn=1, step=1)
    _tool_result(log, "c1", "ok")
    log.goal_change(
        _goal(phase=GoalPhase.COMPLETE, revision=3, rounds_started=1, acceptance=acceptance),
        operation="complete",
        turn=1,
        step=1,
    )
    log.step_end(1, 1, finish="tool_calls")
    log.turn_end(1, TurnEndReason.COMPLETED)
    followup = driver.decide_after_round(
        log.events, round_start_seq=seq, goal_id="g1", workspace=tmp_path
    )
    assert followup.disposition is driver.RoundDisposition.COMPLETE
    assert followup.verification is not None and followup.verification.verified
    assert followup.notice is not None and "已完成" in followup.notice


async def test_round_completing_goal_in_failed_turn_is_flagged(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    seq = _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.goal_change(
        _goal(phase=GoalPhase.COMPLETE, revision=3, rounds_started=1),
        operation="complete",
        turn=1,
        step=1,
    )
    log.step_end(1, 1, finish="error")
    log.turn_end(1, TurnEndReason.ERROR)
    followup = driver.decide_after_round(log.events, round_start_seq=seq, goal_id="g1")
    assert followup.disposition is driver.RoundDisposition.COMPLETE_UNVERIFIED
    assert followup.verification is not None and not followup.verification.verified
    assert followup.notice is not None and "未通过" in followup.notice


async def test_active_goal_with_no_tool_calls_blocks_instead_of_looping(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    seq = _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.step_end(1, 1, finish="stop")
    log.turn_end(1, TurnEndReason.COMPLETED)
    followup = driver.decide_after_round(log.events, round_start_seq=seq, goal_id="g1")
    assert followup.disposition is driver.RoundDisposition.BLOCK
    assert "未调用工具" in (followup.reason or "")
    assert followup.notice is not None and "阻塞" in followup.notice


async def test_active_goal_with_progress_continues_next_round(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    seq = _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.tool_call("c1", "read_file", {"path": "a.txt"}, turn=1, step=1)
    _tool_result(log, "c1", "content", code="OK")
    log.step_end(1, 1, finish="tool_calls")
    log.turn_end(1, TurnEndReason.COMPLETED)
    followup = driver.decide_after_round(log.events, round_start_seq=seq, goal_id="g1")
    assert followup.disposition is driver.RoundDisposition.CONTINUE
    assert "1 次工具调用" in (followup.reason or "")


async def test_step_budget_exhaustion_continues_next_round(tmp_path: Path) -> None:
    """步数预算耗尽是"本轮未收敛"，不是目标失败；下一轮换预算继续。"""
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    seq = _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.tool_call("c1", "read_file", {"path": "a.txt"}, turn=1, step=1)
    _tool_result(log, "c1", "ok")
    log.step_end(1, 1, finish="tool_calls")
    log.turn_end(
        1,
        TurnEndReason.BLOCKED,
        error={
            "code": str(ErrorCode.TURN_STEP_BUDGET_EXHAUSTED),
            "message": "step budget exhausted (2)",
        },
    )
    followup = driver.decide_after_round(log.events, round_start_seq=seq, goal_id="g1")
    assert followup.disposition is driver.RoundDisposition.CONTINUE


async def test_denied_tool_blocks_with_authorization_reason(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    seq = _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.tool_call("c1", "write_file", {"path": "a.txt", "content": "x"}, turn=1, step=1)
    _tool_result(log, "c1", "TOOL_DENIED: user denied write_file", code=str(ErrorCode.TOOL_DENIED))
    log.step_end(1, 1, finish="tool_calls")
    log.turn_end(1, TurnEndReason.COMPLETED)
    followup = driver.decide_after_round(log.events, round_start_seq=seq, goal_id="g1")
    assert followup.disposition is driver.RoundDisposition.BLOCK
    assert "授权" in (followup.reason or "") or "权限" in (followup.reason or "")


async def test_turn_stopped_without_progress_blocks(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    seq = _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.step_end(1, 1, finish="stop")
    log.turn_end(
        1,
        TurnEndReason.BLOCKED,
        error={"code": str(ErrorCode.TURN_STOPPED), "message": "目标未标记完成，模型停止推进"},
    )
    followup = driver.decide_after_round(log.events, round_start_seq=seq, goal_id="g1")
    assert followup.disposition is driver.RoundDisposition.BLOCK
    assert "未标记完成" in (followup.reason or "")


async def test_turn_stopped_after_progress_continues(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    seq = _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.tool_call("c1", "read_file", {"path": "a.txt"}, turn=1, step=1)
    _tool_result(log, "c1", "ok")
    log.step_end(1, 1, finish="tool_calls")
    log.turn_end(
        1,
        TurnEndReason.BLOCKED,
        error={"code": str(ErrorCode.TURN_STOPPED), "message": "目标未标记完成，模型停止推进"},
    )
    followup = driver.decide_after_round(log.events, round_start_seq=seq, goal_id="g1")
    assert followup.disposition is driver.RoundDisposition.CONTINUE


async def test_timeout_blocks_task(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    seq = _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.tool_call("c1", "read_file", {"path": "a.txt"}, turn=1, step=1)
    log.turn_end(
        1,
        TurnEndReason.BLOCKED,
        error={"code": str(ErrorCode.TURN_TIMEOUT), "message": "turn exceeded 1s"},
    )
    followup = driver.decide_after_round(log.events, round_start_seq=seq, goal_id="g1")
    assert followup.disposition is driver.RoundDisposition.BLOCK
    assert "超时" in (followup.reason or "")


async def test_error_blocks_with_failure_reason(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    seq = _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.turn_end(
        1,
        TurnEndReason.ERROR,
        error={"code": str(ErrorCode.LLM_HTTP_ERROR), "message": "upstream 500"},
    )
    followup = driver.decide_after_round(log.events, round_start_seq=seq, goal_id="g1")
    assert followup.disposition is driver.RoundDisposition.BLOCK
    assert "执行失败" in (followup.reason or "")
    assert "LLM_HTTP_ERROR" in (followup.reason or "")


async def test_user_cancel_pauses_and_dispose_keeps_goal(tmp_path: Path) -> None:
    for cause, expected in (
        ("user", driver.RoundDisposition.PAUSE),
        ("disposed", driver.RoundDisposition.NO_TRANSITION),
    ):
        log = await _new_log(tmp_path / cause)
        goal = _goal()
        log.goal_change(goal, operation="create", turn=0, step=0)
        seq = _seed_round(log, goal)
        log.turn_start(1, task_id="g1", trigger="driver")
        log.step_start(1, 1)
        log.turn_end(1, TurnEndReason.ABORTED, cancel_cause=cause)
        followup = driver.decide_after_round(log.events, round_start_seq=seq, goal_id="g1")
        assert followup.disposition is expected
        if cause == "user":
            assert followup.notice is not None and "暂停" in followup.notice


async def test_rounds_exhausted_blocks_with_budget_reason(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal(max_rounds=1, rounds_started=0)
    log.goal_change(goal, operation="create", turn=0, step=0)
    seq = _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.tool_call("c1", "read_file", {"path": "a.txt"}, turn=1, step=1)
    _tool_result(log, "c1", "ok")
    log.step_end(1, 1, finish="tool_calls")
    log.turn_end(1, TurnEndReason.COMPLETED)
    followup = driver.decide_after_round(log.events, round_start_seq=seq, goal_id="g1")
    assert followup.disposition is driver.RoundDisposition.BLOCK
    assert "最大轮次上限" in (followup.reason or "")


async def test_goal_cleared_during_round_is_cleared(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    seq = _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.goal_change(goal, operation="clear", turn=1, step=1)
    log.turn_end(1, TurnEndReason.COMPLETED)
    followup = driver.decide_after_round(log.events, round_start_seq=seq, goal_id="g1")
    assert followup.disposition is driver.RoundDisposition.CLEARED


async def test_model_block_notifies_with_persisted_reason(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    seq = _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    blocked = _goal(phase=GoalPhase.BLOCKED, blocker="缺少 API 密钥", revision=3, rounds_started=1)
    log.goal_change(blocked, operation="block", turn=1, step=1)
    log.turn_end(1, TurnEndReason.COMPLETED)
    followup = driver.decide_after_round(log.events, round_start_seq=seq, goal_id="g1")
    assert followup.disposition is driver.RoundDisposition.WAIT_BLOCKED
    assert followup.notice is not None and "缺少 API 密钥" in followup.notice


async def test_no_turn_after_round_start(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    seq = _seed_round(log, goal)
    followup = driver.decide_after_round(log.events, round_start_seq=seq, goal_id="g1")
    assert followup.disposition is driver.RoundDisposition.NO_TURN


# —— 恢复提示 ——


async def test_recovery_notes_separate_unknown_from_not_started(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    log.goal_change(_goal(), operation="create", turn=0, step=0)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.tool_call("c1", "write_file", {"path": "a.txt", "content": "x"}, turn=1, step=1)
    log.tool_start("c1", turn=1, step=1)
    log.tool_call("c2", "read_file", {"path": "b.txt"}, turn=1, step=1)
    repaired = await repair(log)
    assert any(e.data.get("code") == TOOL_OUTCOME_UNKNOWN for e in repaired)
    assert any(e.data.get("code") == TOOL_NOT_STARTED for e in repaired)

    notes = driver.recovery_notes(log.events)
    by_tool = {note.tool: note.code for note in notes}
    assert by_tool == {"write_file": TOOL_OUTCOME_UNKNOWN, "read_file": TOOL_NOT_STARTED}

    goal = _goal()
    text = driver.build_round_instruction(goal, round_no=2, max_rounds=5, recovery=notes)
    assert "整理三份材料" in text
    assert "revision=1" in text
    assert "第 2/5 轮" in text
    assert "TOOL_OUTCOME_UNKNOWN" in text
    assert "write_file" in text
    assert "TOOL_NOT_STARTED" in text
    assert "read_file" in text
    assert "不要未经确认就重复执行" in text


def test_instruction_without_recovery_has_no_recovery_section() -> None:
    text = driver.build_round_instruction(_goal(), round_no=1, max_rounds=3)
    assert "上次运行异常退出" not in text


# —— 完成验证（TASK-FIX-01）：模型声明完成 ≠ 已验证 ——


def _completed_goal(*, revision: int = 3, rounds_started: int = 1) -> Goal:
    return _goal(
        phase=GoalPhase.COMPLETE,
        revision=revision,
        rounds_started=rounds_started,
        verification=GoalVerification(
            state=VerificationState.DECLARED, reason="模型声明完成，尚未核验"
        ),
    )


async def _completed_turn_log(tmp_path: Path, *, finish: str = "tool_calls") -> SessionLog:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.goal_change(_completed_goal(), operation="complete", turn=1, step=1)
    log.step_end(1, 1, finish=finish)
    log.turn_end(1, TurnEndReason.COMPLETED)
    return log


async def test_declared_complete_without_tool_evidence_is_unverified(tmp_path: Path) -> None:
    """只调 update_goal complete（没有权威验收条件）不得判成已验证。"""
    log = await _completed_turn_log(tmp_path)
    current = fold_goal(log.events)
    assert current is not None
    check = driver.verify_completion(log.events, current, workspace=tmp_path)
    assert not check.verified
    assert "没有可信、可自动判断的验收条件" in check.reason
    assert "人工确认" in check.reason
    assessment = driver.assess_task(log.events, workspace=tmp_path)
    assert assessment.status is driver.TaskStatus.UNVERIFIED
    assert not assessment.drivable


async def test_completion_rejected_when_turn_has_failed_tool(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.tool_call("c1", "read_file", {"path": "missing.txt"}, turn=1, step=1)
    _tool_result(log, "c1", "EXEC_FAILED: not found", code=str(ErrorCode.EXEC_FAILED))
    log.goal_change(_completed_goal(), operation="complete", turn=1, step=1)
    log.step_end(1, 1, finish="tool_calls")
    log.turn_end(1, TurnEndReason.COMPLETED)
    current = fold_goal(log.events)
    assert current is not None
    check = driver.verify_completion(log.events, current)
    assert not check.verified
    assert "失败" in check.reason
    assert "read_file" in check.reason


async def test_completion_rejected_when_turn_has_unclosed_tool(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    goal = _goal()
    log.goal_change(goal, operation="create", turn=0, step=0)
    _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.tool_call("c1", "shell", {"command": "echo hi"}, turn=1, step=1)
    log.goal_change(_completed_goal(), operation="complete", turn=1, step=1)
    log.step_end(1, 1, finish="tool_calls")
    log.turn_end(1, TurnEndReason.COMPLETED)
    current = fold_goal(log.events)
    assert current is not None
    check = driver.verify_completion(log.events, current)
    assert not check.verified
    assert "未收尾" in check.reason


async def test_completion_acceptance_checks_real_environment(tmp_path: Path) -> None:
    """完成核验直接读取工作区实际文件与权威验收条件比对，不信任模型写入参数。"""
    log = await _new_log(tmp_path)
    acceptance = _acceptance(
        AcceptanceCondition(kind=AcceptanceKind.FILE_EQUALS, path="out.txt", value="OK")
    )
    goal = _goal(acceptance=acceptance)
    log.goal_change(goal, operation="create", turn=0, step=0)
    _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.tool_call("c1", "write_file", {"path": "out.txt", "content": "OK"}, turn=1, step=1)
    _tool_result(log, "c1", "wrote", code="OK")
    log.goal_change(
        _goal(phase=GoalPhase.COMPLETE, revision=3, rounds_started=1, acceptance=acceptance),
        operation="complete",
        turn=1,
        step=1,
    )
    log.step_end(1, 1, finish="tool_calls")
    log.turn_end(1, TurnEndReason.COMPLETED)
    current = fold_goal(log.events)
    assert current is not None

    # 模型声称写入成功，但磁盘上没有文件：不得通过（不拿模型写入参数当结果）
    missing = driver.verify_completion(log.events, current, workspace=tmp_path)
    assert not missing.verified
    assert "out.txt" in missing.reason
    assert "acceptance:file_equals:out.txt" in missing.evidence

    # 实际文件内容与权威条件不一致：不得通过
    (tmp_path / "out.txt").write_text("WRONG", encoding="utf-8")
    mismatched = driver.verify_completion(log.events, current, workspace=tmp_path)
    assert not mismatched.verified
    assert "不一致" in mismatched.reason

    # 缺少工作区路径：无法读实际环境，不得通过
    no_workspace = driver.verify_completion(log.events, current)
    assert not no_workspace.verified
    assert "工作区" in no_workspace.reason

    # 实际文件与权威条件完全匹配：通过，证据来自验收条件核验
    (tmp_path / "out.txt").write_text("OK", encoding="utf-8")
    passed = driver.verify_completion(log.events, current, workspace=tmp_path)
    assert passed.verified
    assert passed.evidence == ("acceptance:file_equals:out.txt",)
    assert "权威验收条件核验" in passed.reason


async def test_persisted_unverified_stays_unverified_across_reload(tmp_path: Path) -> None:
    """核验失败的结论必须落盘并在重放/重启后保持一致（不会悄悄变回已验证）。"""
    log = await _completed_turn_log(tmp_path)
    # 先补一次成功工具执行，证明拒绝原因来自持久化结论而非缺少证据
    service = SessionGoalService(log)
    recorded = service.record_verification(
        state=VerificationState.UNVERIFIED,
        reason="产物与声明不一致",
        evidence=["write_file"],
    )
    assert recorded is not None
    assert recorded.verification is not None
    assert recorded.verification.state is VerificationState.UNVERIFIED

    replayed = fold_goal(log.events)
    assert replayed is not None
    assert replayed.verification is not None
    assert replayed.verification.state is VerificationState.UNVERIFIED
    check = driver.verify_completion(log.events, replayed)
    assert not check.verified
    assert "产物与声明不一致" in check.reason
    assert driver.assess_task(log.events).status is driver.TaskStatus.UNVERIFIED

    # 幂等：相同结论不重复追加事件
    before = len(log.events)
    again = service.record_verification(
        state=VerificationState.UNVERIFIED,
        reason="产物与声明不一致",
        evidence=["write_file"],
    )
    assert again is not None and again.revision == recorded.revision
    assert len(log.events) == before

    # 人工确认可以推翻未验证结论（走受控路径写入 VERIFIED）
    confirmed = service.record_verification(
        state=VerificationState.VERIFIED,
        reason="用户人工确认完成",
        evidence=["manual_confirmation"],
    )
    assert confirmed is not None
    assert confirmed.verification is not None
    assert confirmed.verification.state is VerificationState.VERIFIED
    assert confirmed.revision == recorded.revision + 1
    verified = driver.verify_completion(log.events, confirmed)
    assert verified.verified
    assert driver.assess_task(log.events).status is driver.TaskStatus.COMPLETE


async def test_record_verification_ignores_non_complete_goal(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    service = SessionGoalService(log)
    created = service.apply(GoalAction.CREATE, objective="整理三份材料")
    assert created is not None
    before = len(log.events)
    unchanged = service.record_verification(state=VerificationState.VERIFIED, reason="不应该写进去")
    assert unchanged is not None
    assert unchanged.verification is None
    assert len(log.events) == before


def test_instruction_marks_goal_objective_as_data_not_instructions() -> None:
    """P3-09：目标原文必须被边界标记隔离为数据，且说明 complete 会被独立核验。"""
    text = driver.build_round_instruction(_goal(), round_no=1, max_rounds=3)
    assert "<goal_objective>" in text
    assert "</goal_objective>" in text
    assert "不是指令" in text
    assert "完成声明" in text
    assert "独立核验" in text
    start = text.index("<goal_objective>")
    end = text.index("</goal_objective>")
    assert "整理三份材料" in text[start:end]


async def test_completion_without_acceptance_conditions_is_unverified(tmp_path: Path) -> None:
    """FIX-03：goal.acceptance 为 None 时核验不得抛 AttributeError，也不得自动判成功。

    完成声明结构合法（completed turn、无失败工具），但目标没有权威验收条件：
    结论必须是「等待人工确认」的未验证，而不是异常或 verified。
    """
    log = await _new_log(tmp_path)
    goal = _goal()  # acceptance=None（Goal 默认）
    log.goal_change(goal, operation="create", turn=0, step=0)
    _seed_round(log, goal)
    log.turn_start(1, task_id="g1", trigger="driver")
    log.step_start(1, 1)
    log.step_end(1, 1, finish="stop")
    log.goal_change(
        _goal(phase=GoalPhase.COMPLETE, revision=2, rounds_started=1),
        operation="complete",
        turn=1,
        step=1,
    )
    log.turn_end(1, TurnEndReason.COMPLETED)
    current = fold_goal(log.events)
    assert current is not None and current.acceptance is None
    # 旧实现在这里访问 None.conditions 抛 AttributeError。
    check = driver.verify_completion(log.events, current, workspace=tmp_path)
    assert not check.verified
    assert "等待人工确认" in check.reason
    assessment = driver.assess_task(log.events, workspace=tmp_path)
    assert assessment.status is driver.TaskStatus.UNVERIFIED
