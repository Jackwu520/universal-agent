"""目标的契约测试。

测三件会悄悄坏掉的事——它们都不会报错，只会让行为变差：

1. **目标被压缩掉**：它必须是独立事件，不能混进消息流，否则一次压缩就没了；
2. **旧目标粘住新话题**：提示词里只能有"存在性"，不能有目标原文；
3. **修订号形同虚设**：拿旧视图改目标必须失败，而不是静默覆盖。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from fakes.fake_llm import text_stream, tool_stream
from fakes.loop_harness import Harness, types_of
from universal_agent.agent.context.session.events import SessionEventType
from universal_agent.agent.context.session.goal import SessionGoalService, fold_goal
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.projection import goal_of
from universal_agent.agent.kernel.types.goal import (
    Goal,
    GoalAction,
    GoalError,
    GoalPhase,
    GoalStaleError,
    VerificationState,
    transition,
)
from universal_agent.security.policy.permission import PermissionMode

NOW = "2026-12-07T12:00:00+00:00"
OBJECTIVE = "把登录页的样式改成和设计稿一致"


def _new(action: GoalAction = GoalAction.CREATE, current: Goal | None = None, **kw: object):
    return transition(
        current,
        action,
        new_id="g9",
        now=NOW,
        objective=kw.pop("objective", OBJECTIVE if action is GoalAction.CREATE else None),
        **kw,
    )


def test_create_starts_active_at_revision_one() -> None:
    goal = _new()
    assert goal is not None
    assert goal.phase is GoalPhase.ACTIVE
    assert goal.revision == 1
    assert goal.id == "g9"


def test_second_create_is_refused_while_unfinished() -> None:
    """两个目标并存 = 模型同时朝两个方向使劲，两边都只做一半。"""
    goal = _new()
    with pytest.raises(GoalError) as exc:
        _new(current=goal, objective="另一个目标")
    assert "clear" in str(exc.value)  # 报错必须告诉它怎么解套


def test_completed_goal_can_be_replaced() -> None:
    done = _new(GoalAction.COMPLETE, _new(), revision=1)
    assert done is not None and done.finished
    fresh = _new(current=done, objective="新的目标")
    assert fresh is not None and fresh.objective == "新的目标"


def test_complete_is_only_a_declaration_not_verified() -> None:
    """complete 只登记模型声明；模型无法自己把核验状态写成 verified。"""
    done = _new(GoalAction.COMPLETE, _new(), revision=1)
    assert done is not None
    assert done.verification is not None
    assert done.verification.state is VerificationState.DECLARED


def test_edit_on_finished_goal_is_refused() -> None:
    """已完成的目标不允许被 edit 改写验收条件；要新目标就 clear 再 create。"""
    done = _new(GoalAction.COMPLETE, _new(), revision=1)
    with pytest.raises(GoalError):
        _new(GoalAction.EDIT, done, revision=done.revision, objective="把标准改松一点")


def test_stale_revision_is_rejected_with_its_own_code() -> None:
    goal = _new()
    with pytest.raises(GoalStaleError) as exc:
        _new(GoalAction.COMPLETE, goal, revision=0)
    assert str(exc.value.__class__.code) == "GOAL_STALE"


def test_missing_revision_is_rejected() -> None:
    goal = _new()
    with pytest.raises(GoalError):
        _new(GoalAction.PAUSE, goal)


def test_pause_only_from_active_and_resume_clears_blocker() -> None:
    paused = _new(GoalAction.PAUSE, _new(), revision=1)
    assert paused is not None and paused.phase is GoalPhase.PAUSED
    with pytest.raises(GoalError):
        _new(GoalAction.PAUSE, paused, revision=paused.revision)

    blocked = _new(GoalAction.BLOCK, paused, revision=paused.revision, blocker="等设计稿")
    assert blocked is not None and blocked.blocker == "等设计稿"
    resumed = _new(GoalAction.RESUME, blocked, revision=blocked.revision)
    assert resumed is not None and resumed.phase is GoalPhase.ACTIVE
    # 恢复后必须清掉原因，否则模型下一轮会把已经解决的理由再讲一遍。
    assert resumed.blocker is None


def test_block_needs_a_reason() -> None:
    with pytest.raises(GoalError):
        _new(GoalAction.BLOCK, _new(), revision=1)


def test_clear_returns_none() -> None:
    assert _new(GoalAction.CLEAR, _new(), revision=1) is None


async def _log(tmp_path: Path) -> SessionLog:
    from universal_agent.agent.context.session.store import JsonlStore
    from universal_agent.agent.kernel.types.clock import FrozenClock
    from universal_agent.agent.kernel.types.ids import new_session_id

    clock = FrozenClock(start=datetime(2026, 12, 7, 12, 0, tzinfo=UTC))
    return await SessionLog.create(
        JsonlStore(tmp_path / "sessions"), clock, session_id=new_session_id(), cwd=str(tmp_path)
    )


async def test_service_is_replayable_and_clear_leaves_a_tombstone(tmp_path: Path) -> None:
    log = await _log(tmp_path)
    service = SessionGoalService(log)

    created = service.apply(GoalAction.CREATE, objective=OBJECTIVE)
    assert created is not None and service.get() == created
    # 折叠是纯函数：同一个事件流重算一次必须得到同一个结果。
    assert fold_goal(log.events) == created

    service.apply(GoalAction.CLEAR, revision=created.revision)
    assert service.get() is None
    assert goal_of(log.events) is None
    # 墓碑：清掉的那一个仍然留在事件里，事后说得清"清掉的是什么"。
    cleared = [e for e in log.events if e.type is SessionEventType.GOAL_CHANGE][-1]
    assert cleared.data["operation"] == "clear"
    assert cleared.data["goal"]["objective"] == OBJECTIVE


async def test_goal_never_becomes_a_model_message(tmp_path: Path) -> None:
    """目标必须是控制面事件。混进消息流，压缩时就会被摘要掉。"""
    log = await _log(tmp_path)
    SessionGoalService(log).apply(GoalAction.CREATE, objective=OBJECTIVE)
    assert log.surface() == []


async def test_create_lands_as_its_own_event(tmp_path: Path) -> None:
    script = [
        tool_stream(
            [
                (
                    "c1",
                    "update_goal",
                    {"action": "create", "objective": OBJECTIVE},
                )
            ]
        ),
        text_stream("记下了"),
    ]
    harness = Harness(tmp_path, script, mode=PermissionMode.ALLOW)
    agent, _, log = await harness.build()
    agent.send("帮我把登录页改好，跨好几轮")
    result = await agent.run_turn()

    assert result is not None
    assert SessionEventType.GOAL_CHANGE in types_of(log)
    payload = next(e for e in log.events if e.type is SessionEventType.GOAL_CHANGE)
    assert payload.data["operation"] == "create"
    assert payload.data["goal"]["objective"] == OBJECTIVE


async def test_prompt_reports_existence_but_never_the_objective(tmp_path: Path) -> None:
    """这条是"换了话题还在讲老主题"的防线：提示词里不许出现目标原文。"""
    script = [
        tool_stream([("c1", "update_goal", {"action": "create", "objective": OBJECTIVE})]),
        text_stream("记下了"),
        text_stream("好的，聊别的"),
    ]
    harness = Harness(tmp_path, script, mode=PermissionMode.ALLOW)
    agent, fake, _ = await harness.build()
    agent.send("帮我把登录页改好")
    await agent.run_turn()
    agent.send("不说这个了，帮我看看别的问题")
    await agent.run_turn()

    system_text = fake.requests[-1].messages[0].text
    assert "未完成的目标" in system_text
    assert OBJECTIVE not in system_text


async def test_second_goal_is_refused_then_clear_removes_the_note(tmp_path: Path) -> None:
    """拒绝 → 清除 → 提示词里那一行消失。这条覆盖"换话题"的完整动作链。"""
    script = [
        tool_stream([("c1", "update_goal", {"action": "create", "objective": OBJECTIVE})]),
        text_stream("记下了"),
        tool_stream([("c2", "update_goal", {"action": "create", "objective": "另一个目标"})]),
        text_stream("先清掉旧的"),
        tool_stream([("c3", "update_goal", {"action": "clear", "revision": 1})]),
        text_stream("好，聊别的"),
    ]
    harness = Harness(tmp_path, script, mode=PermissionMode.ALLOW)
    agent, fake, log = await harness.build()
    agent.send("立个目标")
    await agent.run_turn()
    assert "未完成的目标" in fake.requests[-1].messages[0].text

    agent.send("再立一个")
    await agent.run_turn()
    # 并存必须被拒，且错误里要指出怎么解套（clear），否则模型只会反复重试。
    results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
    rejected = results[-1].data["message"]
    assert rejected["is_error"] is True
    assert "clear" in str(rejected["content"])

    agent.send("算了，不要这个目标了")
    await agent.run_turn()
    assert SessionGoalService(log).get() is None
    # 清掉之后提示词里不该再有那一行——否则用户换话题时它还会把模型拉回去。
    assert "未完成的目标" not in fake.requests[-1].messages[0].text


def test_goal_render_scopes_background_driver_and_shows_verification() -> None:
    """P3-07：续跑文案限定“服务运行时”；核验状态如实展示，declared 不是 verified。"""
    from universal_agent.agent.kernel.types.goal import GoalVerification
    from universal_agent.extensions.capabilities.tools.definitions.goal import (
        UpdateGoalArgs,
        _render,
    )

    description = UpdateGoalArgs.model_fields["max_rounds"].description or ""
    assert "仅当本服务运行时" in description

    active = _new()
    rendered_active = _render(active)
    assert "仅服务运行时" in rendered_active
    assert "尚未核验" in rendered_active

    declared = _new(GoalAction.COMPLETE, active, revision=active.revision)
    assert declared is not None
    shown_declared = _render(declared)
    assert "declared" in shown_declared
    assert "尚未经独立核验" in shown_declared

    verified = declared.model_copy(
        update={
            "verification": GoalVerification(state=VerificationState.VERIFIED, reason="产物已比对")
        }
    )
    assert "verified" in _render(verified)
    assert "产物已比对" in _render(verified)

    unverified = declared.model_copy(
        update={
            "verification": GoalVerification(
                state=VerificationState.UNVERIFIED, reason="产物核验未通过"
            )
        }
    )
    shown_unverified = _render(unverified)
    assert "unverified" in shown_unverified
    assert "产物核验未通过" in shown_unverified
