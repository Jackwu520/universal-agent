"""G-01 / F-03：Goal 写入统一走 `SessionGoalService`（斜杠命令与 round_start 检查点）。

两处曾经绕过服务层直写 `log.goal_change`：

1. `interfaces/api/support.py::_run_command` 的斜杠命令（`/goal clear`）——直写既不校验
   修订号，也不带操作者身份；现在必须经 `SessionGoalService.apply`（CAS + `author=USER`），
   且事件载荷（墓碑快照、operation、turn/step）与返回给用户的文本保持兼容。
2. `task/rounds.py::execute_driven_round` 的 `round_start` 检查点——`round_start` 不是
   `GoalAction`（状态机动作表里不该有它），但落盘必须留在 `SessionGoalService` 这一族
   入口里：同样做目标存在/ID/修订号 CAS 校验，校验失败一个字都不写，事件形状不回归。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from universal_agent.interfaces.api.support import _run_command
from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.goal import (
    AcceptanceCondition,
    AcceptanceKind,
    Goal,
    GoalAcceptance,
    GoalAction,
    GoalError,
    GoalOrigin,
    GoalPhase,
    GoalStaleError,
)
from universal_agent.kernel.ids import new_session_id
from universal_agent.session import commands
from universal_agent.session.events import SessionEventType
from universal_agent.session.goal import SessionGoalService, fold_goal
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore
from universal_agent.task.rounds import _RoundGoalService

NOW = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
NOW_ISO = NOW.isoformat(timespec="seconds")


async def _log(tmp_path: Path, clock: FrozenClock | None = None) -> SessionLog:
    return await SessionLog.create(
        JsonlStore(tmp_path / "sessions"),
        clock or FrozenClock(start=NOW),
        session_id=new_session_id(),
        cwd=str(tmp_path),
    )


def _goal(
    *,
    revision: int = 1,
    rounds_started: int = 0,
    max_rounds: int = 3,
    phase: GoalPhase = GoalPhase.ACTIVE,
    acceptance: GoalAcceptance | None = None,
) -> Goal:
    return Goal(
        id="g1",
        objective="把登录页改好",
        phase=phase,
        revision=revision,
        rounds_started=rounds_started,
        max_rounds=max_rounds,
        acceptance=acceptance,
        created_at=NOW_ISO,
        updated_at=NOW_ISO,
    )


def _goal_events(log: SessionLog) -> list:
    return [event for event in log.events if event.type is SessionEventType.GOAL_CHANGE]


# —— 斜杠命令：/goal clear 经 SessionGoalService.apply 落盘 ——


async def test_slash_goal_clear_keeps_tombstone_payload_and_reply_text(tmp_path: Path) -> None:
    log = await _log(tmp_path)
    created = SessionGoalService(log, clock=FrozenClock(start=NOW)).apply(
        GoalAction.CREATE,
        objective="把登录页改好",
        author=GoalOrigin.USER,
        turn=2,
        step=0,
    )
    assert created is not None
    command = commands.parse("/goal clear")
    assert command is not None

    result = await _run_command(log, command)

    # 回复文本与返回结构逐字兼容（调用方/界面按它渲染）。
    assert result == {
        "command": "/goal clear",
        "text": f"已清除目标（{created.id}）：把登录页改好",
        "operation": "clear",
        "goal": None,
    }
    # 命令输入仍作为用户消息落盘，且排在 goal/change 之前。
    assert log.events[-2].type is SessionEventType.USER_MESSAGE
    assert log.events[-1].type is SessionEventType.GOAL_CHANGE

    goal_events = _goal_events(log)
    assert len(goal_events) == 2, "clear 只写一条墓碑事件，不产生额外修订"
    cleared = goal_events[-1]
    assert cleared.data["operation"] == "clear"
    # 墓碑是被清掉的那一个快照：修订号/时间戳不被 clear 改写（没有凭空 +1）。
    assert cleared.data["goal"] == created.model_dump(mode="json")
    assert cleared.data["turn"] == 2
    assert cleared.data["step"] == 0
    assert fold_goal(log.events) is None
    assert SessionGoalService(log).get() is None


async def test_slash_goal_clear_delegates_to_goal_service_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """斜杠命令不再直写 goal_change：必须带当前修订号与 USER 身份调 apply。"""
    log = await _log(tmp_path)
    created = SessionGoalService(log, clock=FrozenClock(start=NOW)).apply(
        GoalAction.CREATE, objective="把登录页改好", author=GoalOrigin.USER, turn=2, step=0
    )
    assert created is not None

    calls: list[tuple[GoalAction, dict]] = []
    original = SessionGoalService.apply

    def spy(self: SessionGoalService, action: GoalAction, **kwargs: object) -> Goal | None:
        calls.append((action, dict(kwargs)))
        return original(self, action, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(SessionGoalService, "apply", spy)

    result = await _run_command(log, commands.Command(name="goal", args="clear"))

    assert result["operation"] == "clear"
    assert len(calls) == 1
    action, kwargs = calls[0]
    assert action is GoalAction.CLEAR
    # 修订号 CAS：带的是命令执行前读到的当前 revision。
    assert kwargs["revision"] == created.revision
    # 用户亲手打的命令按可信入口落盘（否则模型身份不能清除用户/已完成目标）。
    assert kwargs["author"] is GoalOrigin.USER
    assert kwargs["turn"] == 2
    assert kwargs["step"] == 0


async def test_slash_goal_clear_allows_user_to_clear_completed_goal_with_acceptance(
    tmp_path: Path,
) -> None:
    """已完成且带权威验收条件的目标，用户仍可清除（author=USER 生效）。"""
    log = await _log(tmp_path)
    acceptance = GoalAcceptance(
        conditions=[AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="result.txt")],
        source="user:test",
        version=1,
    )
    goal = _goal(phase=GoalPhase.COMPLETE, revision=4, acceptance=acceptance)
    log.goal_change(goal, operation="complete", turn=0, step=0)

    result = await _run_command(log, commands.Command(name="goal", args="clear"))

    assert result["operation"] == "clear"
    assert "已清除目标（g1）" in result["text"]
    cleared = _goal_events(log)[-1]
    assert cleared.data["operation"] == "clear"
    assert cleared.data["goal"]["phase"] == "complete"
    assert cleared.data["goal"]["acceptance"] == acceptance.model_dump(mode="json")
    assert fold_goal(log.events) is None


async def test_slash_goal_view_does_not_write_goal_change(tmp_path: Path) -> None:
    log = await _log(tmp_path)
    service = SessionGoalService(log, clock=FrozenClock(start=NOW))
    created = service.apply(GoalAction.CREATE, objective="把登录页改好", author=GoalOrigin.USER)
    assert created is not None
    before = len(_goal_events(log))

    result = await _run_command(log, commands.Command(name="goal"))

    assert result["text"] == commands.describe(created)
    assert result["operation"] is None
    assert result["goal"] == created.model_dump(mode="json")
    assert len(_goal_events(log)) == before


# —— round_start 检查点：经 SessionGoalService 一族入口落盘，保留 CAS 与事件形状 ——


async def test_round_start_checkpoint_written_by_goal_service(tmp_path: Path) -> None:
    clock = FrozenClock(start=datetime(2026, 12, 26, 10, 0, 5, tzinfo=UTC))
    log = await _log(tmp_path, clock)
    goal = _goal(revision=2, rounds_started=0, max_rounds=3)
    log.goal_change(goal, operation="create", turn=1, step=0)
    service = _RoundGoalService(log, clock=clock)

    next_goal, event = service.record_round_start(goal_id="g1", revision=2, turn=1, step=0)

    assert next_goal.rounds_started == 1
    assert next_goal.revision == 3
    assert next_goal.phase is GoalPhase.ACTIVE
    assert next_goal.updated_at == "2026-12-26T10:00:05+00:00"
    # 事件形状与既有断言一致：operation=round_start、全量快照、turn/step 归属。
    assert event.type is SessionEventType.GOAL_CHANGE
    assert event.data == {
        "operation": "round_start",
        "goal": next_goal.model_dump(mode="json"),
        "turn": 1,
        "step": 0,
    }
    assert log.events[-1] is event
    assert len(_goal_events(log)) == 2
    assert fold_goal(log.events) == next_goal

    # 拿着上一轮的旧视图再开一轮必须被 CAS 拒绝，且不写任何事件。
    before = len(log.events)
    with pytest.raises(GoalStaleError) as exc:
        service.record_round_start(goal_id=next_goal.id, revision=2, turn=1, step=0)
    assert str(exc.value.code) == "GOAL_STALE"
    assert len(log.events) == before
    assert fold_goal(log.events) == next_goal


@pytest.mark.parametrize(
    ("goal", "goal_id", "revision", "error", "needle"),
    [
        (None, "g1", 1, GoalError, "当前没有目标"),
        (_goal(), "g2", 1, GoalError, "目标 ID 不匹配"),
        (_goal(revision=2), "g1", 1, GoalStaleError, "修订号过期"),
        (_goal(phase=GoalPhase.PAUSED), "g1", 1, GoalError, "只有 active 的目标能开新轮"),
        (_goal(rounds_started=3, max_rounds=3), "g1", 1, GoalError, "已达到最大轮次上限"),
    ],
)
async def test_round_start_rejections_write_nothing(
    tmp_path: Path,
    goal: Goal | None,
    goal_id: str,
    revision: int,
    error: type[GoalError],
    needle: str,
) -> None:
    log = await _log(tmp_path)
    if goal is not None:
        log.goal_change(goal, operation="create", turn=0, step=0)
    before = [event.seq for event in log.events]
    service = _RoundGoalService(log, clock=FrozenClock(start=NOW))

    with pytest.raises(error, match=needle) as exc:
        service.record_round_start(goal_id=goal_id, revision=revision, turn=1, step=0)

    if error is GoalStaleError:
        assert str(exc.value.code) == "GOAL_STALE"
    # 任何校验失败都不落事件：日志保持原样，折叠出的目标不变。
    assert [event.seq for event in log.events] == before
    assert fold_goal(log.events) == goal
