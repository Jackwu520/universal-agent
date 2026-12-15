"""权威验收条件与权限契约（FIX-R1）：模型不能设定/弱化/删除用户条件与目标。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from universal_agent.agent.context.session.goal import SessionGoalService, fold_goal
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.goal import (
    AcceptanceCondition,
    AcceptanceKind,
    Goal,
    GoalAcceptance,
    GoalAction,
    GoalError,
    GoalOrigin,
    GoalPhase,
    GoalStaleError,
    VerificationSource,
    VerificationState,
    amend_goal,
    transition,
)
from universal_agent.agent.kernel.types.ids import new_session_id

NOW = "2026-12-07T12:00:00+00:00"
OBJECTIVE = "把结果写入 result.txt，内容为 OK"
OK = AcceptanceCondition(kind=AcceptanceKind.FILE_EQUALS, path="result.txt", value="OK")
EXISTS = AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="result.txt")


def _create_user(**kw: object) -> Goal:
    goal = transition(
        None,
        GoalAction.CREATE,
        new_id="g9",
        now=NOW,
        objective=OBJECTIVE,
        author=GoalOrigin.USER,
        acceptance=[OK],
        acceptance_source="user:test",
        acceptance_note="用户明确给出内容要求",
        **kw,
    )
    assert goal is not None
    return goal


def test_user_create_records_authoritative_acceptance() -> None:
    goal = _create_user()
    assert goal.created_by is GoalOrigin.USER
    assert goal.acceptance is not None
    assert goal.acceptance.version == 1
    assert goal.acceptance.source == "user:test"
    assert goal.acceptance.note == "用户明确给出内容要求"
    assert [c.kind for c in goal.acceptance.conditions] == [AcceptanceKind.FILE_EQUALS]
    assert goal.acceptance.authoritative


def test_model_cannot_set_acceptance_on_create() -> None:
    with pytest.raises(GoalError) as exc:
        transition(
            None,
            GoalAction.CREATE,
            new_id="g9",
            now=NOW,
            objective=OBJECTIVE,
            acceptance=[OK],
        )
    assert "模型不能设定权威验收条件" in exc.value.message


def test_model_create_has_no_acceptance_and_is_marked_model() -> None:
    goal = transition(None, GoalAction.CREATE, new_id="g9", now=NOW, objective=OBJECTIVE)
    assert goal is not None
    assert goal.acceptance is None
    assert goal.created_by is GoalOrigin.MODEL


def test_model_cannot_change_acceptance_or_objective_but_may_budget() -> None:
    goal = _create_user()
    with pytest.raises(GoalError):
        transition(
            goal,
            GoalAction.EDIT,
            new_id="g9",
            now=NOW,
            revision=goal.revision,
            acceptance=[],
        )
    with pytest.raises(GoalError):
        transition(
            goal,
            GoalAction.EDIT,
            new_id="g9",
            now=NOW,
            revision=goal.revision,
            objective="只要写点东西就算完成",
        )
    budget = transition(
        goal,
        GoalAction.EDIT,
        new_id="g9",
        now=NOW,
        revision=goal.revision,
        max_rounds=7,
    )
    assert budget is not None
    assert budget.max_rounds == 7
    assert budget.objective == goal.objective
    assert budget.acceptance == goal.acceptance


def test_model_cannot_clear_user_goal_acceptance_goal_or_finished_goal() -> None:
    user_goal = _create_user()
    with pytest.raises(GoalError):
        transition(
            user_goal,
            GoalAction.CLEAR,
            new_id="g9",
            now=NOW,
            revision=user_goal.revision,
        )

    model_goal = transition(None, GoalAction.CREATE, new_id="g2", now=NOW, objective=OBJECTIVE)
    assert model_goal is not None
    # 模型自己建的、无权威条件、未完成的普通目标仍可按原语义清除
    assert (
        transition(
            model_goal,
            GoalAction.CLEAR,
            new_id="g2",
            now=NOW,
            revision=model_goal.revision,
        )
        is None
    )

    with_acceptance = model_goal.model_copy(
        update={"acceptance": GoalAcceptance(conditions=[EXISTS], source="user", version=1)}
    )
    with pytest.raises(GoalError):
        transition(
            with_acceptance,
            GoalAction.CLEAR,
            new_id="g2",
            now=NOW,
            revision=with_acceptance.revision,
        )

    declared = transition(
        user_goal,
        GoalAction.COMPLETE,
        new_id="g9",
        now=NOW,
        revision=user_goal.revision,
    )
    assert declared is not None
    with pytest.raises(GoalError):
        transition(
            declared,
            GoalAction.CLEAR,
            new_id="g9",
            now=NOW,
            revision=declared.revision,
        )


def test_user_amend_updates_version_invalidates_verification_and_keeps_history() -> None:
    goal = _create_user()
    done = goal.model_copy(
        update={
            "phase": GoalPhase.COMPLETE,
            "revision": 5,
            "verification": None,
        }
    )
    amended = amend_goal(
        done,
        now=NOW,
        revision=5,
        objective="把结果写入 result.txt，内容为 OK 且保留来源",
        acceptance=[OK, EXISTS],
        acceptance_source="user:cli",
        acceptance_note="补充要求",
    )
    assert amended.revision == 6
    assert amended.objective.endswith("保留来源")
    assert amended.acceptance is not None
    assert amended.acceptance.version == 2
    assert amended.acceptance.source == "user:cli"
    assert len(amended.acceptance.conditions) == 2
    # 目标定义/条件变了，旧核验结论必须作废
    assert amended.verification is None

    with pytest.raises(GoalStaleError):
        amend_goal(done, now=NOW, revision=4, acceptance=[EXISTS])
    with pytest.raises(GoalError):
        amend_goal(done, now=NOW, revision=5)


def test_user_can_amend_completed_goal_but_model_cannot() -> None:
    goal = _create_user()
    done = transition(
        goal,
        GoalAction.COMPLETE,
        new_id="g9",
        now=NOW,
        revision=goal.revision,
    )
    assert done is not None
    with pytest.raises(GoalError):
        transition(
            done,
            GoalAction.EDIT,
            new_id="g9",
            now=NOW,
            revision=done.revision,
            objective="弱化",
        )
    # 用户/可信入口可以修改已完成目标并刷新版本、作废旧核验
    verified = done.model_copy(
        update={
            "verification": done.verification.model_copy(
                update={"state": VerificationState.VERIFIED}
            )
            if done.verification is not None
            else None
        }
    )
    updated = transition(
        verified,
        GoalAction.EDIT,
        new_id="g9",
        now=NOW,
        revision=verified.revision,
        acceptance=[EXISTS],
        acceptance_source="user:test",
        author=GoalOrigin.USER,
    )
    assert updated is not None
    assert updated.acceptance is not None and updated.acceptance.version == 2
    assert updated.verification is None


async def _log(tmp_path: Path) -> SessionLog:
    clock = FrozenClock(start=datetime(2026, 12, 7, 12, 0, tzinfo=UTC))
    return await SessionLog.create(
        JsonlStore(tmp_path / "sessions"), clock, session_id=new_session_id(), cwd=str(tmp_path)
    )


async def test_service_amend_and_manual_verify_audit_fields(tmp_path: Path) -> None:
    log = await _log(tmp_path)
    service = SessionGoalService(log)
    created = service.apply(
        GoalAction.CREATE,
        objective=OBJECTIVE,
        acceptance=[OK],
        acceptance_source="user:test",
        acceptance_note="初始条件",
        author=GoalOrigin.USER,
    )
    assert created is not None and created.acceptance is not None
    declared = service.apply(GoalAction.COMPLETE, revision=created.revision)
    assert declared is not None and declared.phase is GoalPhase.COMPLETE
    verified = service.record_verification(
        state=VerificationState.UNVERIFIED,
        reason="验收条件未满足",
        evidence=("acceptance:file_equals:result.txt",),
    )
    assert verified is not None

    amended = service.amend_definition(
        goal_id=created.id,
        revision=verified.revision,
        acceptance=[OK, EXISTS],
        source="user:api",
        note="修正条件",
    )
    assert amended.acceptance is not None
    assert amended.acceptance.version == 2
    assert amended.verification is None
    events = [e for e in log.events if e.type.value == "goal/change"]
    operations = [e.data.get("operation") for e in events]
    assert operations[-1] == "amend"
    # 历史保留：旧条件版本仍在事件流里
    versions = [
        ((e.data.get("goal") or {}).get("acceptance") or {}).get("version")
        for e in events
        if isinstance(e.data.get("goal"), dict)
    ]
    assert 1 in versions and 2 in versions

    confirmed = service.record_verification(
        state=VerificationState.VERIFIED,
        reason="用户人工确认完成",
        evidence=("manual_confirmation",),
        source=VerificationSource.MANUAL,
        confirmed_goal_id=amended.id,
        confirmed_revision=amended.revision,
    )
    assert confirmed is not None and confirmed.verification is not None
    assert confirmed.verification.source is VerificationSource.MANUAL
    assert confirmed.verification.confirmed_goal_id == amended.id
    assert confirmed.verification.confirmed_revision == amended.revision

    replayed = fold_goal(log.events)
    assert replayed is not None and replayed.verification is not None
    assert replayed.verification.state is VerificationState.VERIFIED
    assert replayed.verification.source is VerificationSource.MANUAL
