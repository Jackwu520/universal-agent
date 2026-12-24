"""P0-D：`update_goal` 经审批添加 `command_exit_zero` 验收条件。

已拍板口径（2026-12-24）：
1. 「定义时审批一次」：模型经 `update_goal` 添加 `command_exit_zero` 必须过 R4 审批
   （`must_confirm=True`、逐次确认，不被审批记忆 / `full_auto_no_ask` 绕过）；批准后
   核验器可直接执行（仍受超时/工作区约束）。用户/API 创建的条件直接放行。
2. 「仅补空」：`create` 可带；`edit` 仅当目标当前没有任何验收条件时才能补上；已有
   验收条件（用户设定的或此前批准的）模型不能覆盖或删除。文件类条件仍只允许用户/API。

安全底线：未批准、无审批器、拒绝均 fail-closed，handler 不会执行，目标不变。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from universal_agent.kernel.clock import FrozenClock, SystemClock
from universal_agent.kernel.execution import ToolExecution
from universal_agent.kernel.goal import (
    MODEL_APPROVED_ACCEPTANCE_SOURCE,
    AcceptanceCondition,
    AcceptanceKind,
    Goal,
    GoalAcceptance,
    GoalAction,
    GoalError,
    GoalOrigin,
    transition,
)
from universal_agent.kernel.ids import new_session_id
from universal_agent.model.types import ToolCallBlock
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    DangerLevel,
    PermissionMode,
    Policy,
)
from universal_agent.security.policy import UnifiedAuthorizationPolicy
from universal_agent.security.service import AuthorizationService
from universal_agent.session.goal import SessionGoalService
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore
from universal_agent.task.tools.goal import (
    UpdateGoalArgs,
    build_goal_tools,
)
from universal_agent.task.verification import evaluate_acceptance
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import ToolRegistry
from universal_agent.tool.types import ToolContext

NOW = "2026-12-24T12:00:00+00:00"
OBJECTIVE = "生成 result.txt 并让检查通过"
NOTE = "经用户审批，由 update_goal 添加的命令型验收条件"
SESSION = "s_goal_approval"


def _cmd(
    command: str = "echo ok", *, path: str = ".", timeout_s: int | None = None
) -> AcceptanceCondition:
    return AcceptanceCondition(
        kind=AcceptanceKind.COMMAND_EXIT_ZERO, path=path, command=command, timeout_s=timeout_s
    )


FILE_EXISTS = AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="result.txt")


def _user_goal(**kwargs: object) -> Goal:
    goal = transition(
        None,
        GoalAction.CREATE,
        new_id="g_user",
        now=NOW,
        objective=OBJECTIVE,
        author=GoalOrigin.USER,
        **kwargs,
    )
    assert goal is not None
    return goal


def _model_goal() -> Goal:
    goal = transition(None, GoalAction.CREATE, new_id="g_model", now=NOW, objective=OBJECTIVE)
    assert goal is not None
    return goal


def _approved_edit(
    goal: Goal, conditions: list[AcceptanceCondition], **kwargs: object
) -> Goal | None:
    return transition(
        goal,
        GoalAction.EDIT,
        new_id="g_next",
        now=NOW,
        revision=goal.revision,
        acceptance=conditions,
        acceptance_source=MODEL_APPROVED_ACCEPTANCE_SOURCE,
        acceptance_note=NOTE,
        acceptance_approved=True,
        author=GoalOrigin.MODEL,
        **kwargs,
    )


# —— 1~6：kernel 状态机 ——


def test_kernel_unapproved_model_acceptance_keeps_existing_rejections() -> None:
    with pytest.raises(GoalError) as created:
        transition(
            None,
            GoalAction.CREATE,
            new_id="g1",
            now=NOW,
            objective=OBJECTIVE,
            acceptance=[_cmd()],
        )
    assert "模型不能设定权威验收条件" in created.value.message

    goal = _model_goal()
    with pytest.raises(GoalError) as edited:
        transition(
            goal,
            GoalAction.EDIT,
            new_id="g1",
            now=NOW,
            revision=goal.revision,
            acceptance=[_cmd()],
        )
    assert "模型不能修改或删除验收条件" in edited.value.message
    assert goal.acceptance is None


def test_kernel_approved_create_records_model_acceptance() -> None:
    goal = transition(
        None,
        GoalAction.CREATE,
        new_id="g1",
        now=NOW,
        objective=OBJECTIVE,
        acceptance=[_cmd("pytest -q", timeout_s=90)],
        acceptance_source=MODEL_APPROVED_ACCEPTANCE_SOURCE,
        acceptance_note=NOTE,
        acceptance_approved=True,
        author=GoalOrigin.MODEL,
    )
    assert goal is not None
    assert goal.created_by is GoalOrigin.MODEL
    assert goal.acceptance is not None
    assert goal.acceptance.source == MODEL_APPROVED_ACCEPTANCE_SOURCE
    assert goal.acceptance.version == 1
    assert goal.acceptance.note == NOTE
    assert [c.kind for c in goal.acceptance.conditions] == [AcceptanceKind.COMMAND_EXIT_ZERO]
    assert goal.acceptance.conditions[0].command == "pytest -q"
    assert goal.acceptance.conditions[0].timeout_s == 90


def test_kernel_approved_create_rejects_file_conditions_and_empty_list() -> None:
    with pytest.raises(GoalError) as file_exc:
        transition(
            None,
            GoalAction.CREATE,
            new_id="g1",
            now=NOW,
            objective=OBJECTIVE,
            acceptance=[FILE_EXISTS],
            acceptance_source=MODEL_APPROVED_ACCEPTANCE_SOURCE,
            acceptance_note=NOTE,
            acceptance_approved=True,
            author=GoalOrigin.MODEL,
        )
    assert "文件类条件只能由用户/API 设定" in file_exc.value.message

    with pytest.raises(GoalError):
        transition(
            None,
            GoalAction.CREATE,
            new_id="g1",
            now=NOW,
            objective=OBJECTIVE,
            acceptance=[],
            acceptance_source=MODEL_APPROVED_ACCEPTANCE_SOURCE,
            acceptance_note=NOTE,
            acceptance_approved=True,
            author=GoalOrigin.MODEL,
        )


def test_kernel_approved_edit_fills_only_empty_acceptance() -> None:
    for base in (_user_goal(), _model_goal()):
        assert base.acceptance is None
        filled = _approved_edit(base, [_cmd("pytest -q", timeout_s=90)])
        assert filled is not None
        assert filled.objective == base.objective
        assert filled.revision == base.revision + 1
        assert filled.created_by is base.created_by
        assert filled.acceptance is not None
        assert filled.acceptance.version == 1
        assert filled.acceptance.source == MODEL_APPROVED_ACCEPTANCE_SOURCE
        assert filled.acceptance.note == NOTE
        assert [c.kind for c in filled.acceptance.conditions] == [AcceptanceKind.COMMAND_EXIT_ZERO]

    # 已有 acceptance 但条件为空（没有可自动判断的权威条件）也算「空」，允许补上，版本 +1。
    shell = _user_goal().model_copy(
        update={"acceptance": GoalAcceptance(conditions=[], source="user", version=1)}
    )
    refilled = _approved_edit(shell, [_cmd()])
    assert refilled is not None and refilled.acceptance is not None
    assert refilled.acceptance.version == 2
    assert refilled.acceptance.source == MODEL_APPROVED_ACCEPTANCE_SOURCE

    # 模型分支原有 objective 规则不变：即使审批通过也不能改目标原文。
    base = _model_goal()
    with pytest.raises(GoalError) as objective_exc:
        _approved_edit(base, [_cmd()], objective="换个更宽松的说法")
    assert "不能修改目标原文" in objective_exc.value.message

    # 只带 acceptance（不带 max_rounds）已批准 → 允许，不再报「至少改 max_rounds」。
    with pytest.raises(GoalError) as bare_exc:
        transition(
            base,
            GoalAction.EDIT,
            new_id="g_next",
            now=NOW,
            revision=base.revision,
            author=GoalOrigin.MODEL,
        )
    assert "edit 至少要改一样：max_rounds。" == bare_exc.value.message


def test_kernel_approved_edit_cannot_overwrite_existing_acceptance() -> None:
    user_goal = _user_goal(acceptance=[FILE_EXISTS], acceptance_source="user:test")
    approved_goal = _approved_edit(_model_goal(), [_cmd("echo old")])
    assert approved_goal is not None and approved_goal.acceptance is not None

    for goal in (user_goal, approved_goal):
        before = goal.acceptance
        with pytest.raises(GoalError) as exc:
            _approved_edit(goal, [_cmd("echo new")])
        assert "目标已有验收条件" in exc.value.message
        assert "请由用户/API 修改" in exc.value.message
        assert goal.acceptance == before


def test_kernel_model_other_actions_cannot_carry_acceptance() -> None:
    active = _model_goal()
    paused = transition(
        active, GoalAction.PAUSE, new_id="g_pause", now=NOW, revision=active.revision
    )
    assert paused is not None
    cases: list[tuple[Goal, GoalAction, dict[str, object]]] = [
        (active, GoalAction.PAUSE, {}),
        (paused, GoalAction.RESUME, {}),
        (active, GoalAction.COMPLETE, {}),
        (active, GoalAction.BLOCK, {"blocker": "等外部依赖"}),
        (active, GoalAction.CLEAR, {}),
    ]
    for goal, action, extra in cases:
        with pytest.raises(GoalError) as exc:
            transition(
                goal,
                action,
                new_id="g_next",
                now=NOW,
                revision=goal.revision,
                acceptance=[_cmd()],
                acceptance_source=MODEL_APPROVED_ACCEPTANCE_SOURCE,
                acceptance_note=NOTE,
                acceptance_approved=True,
                author=GoalOrigin.MODEL,
                **extra,
            )
        assert exc.value.message == "模型只能在 create/edit 使用验收条件参数。"


# —— 7~8：参数契约与危险等级 ——


def test_update_goal_args_validation_matrix() -> None:
    valid_create = UpdateGoalArgs.model_validate(
        {
            "action": "create",
            "objective": OBJECTIVE,
            "acceptance": [
                {"kind": "command_exit_zero", "path": ".", "command": "echo ok", "timeout_s": 10}
            ],
        }
    )
    assert valid_create.acceptance is not None
    assert valid_create.acceptance[0].timeout_s == 10

    valid_edit = UpdateGoalArgs.model_validate(
        {
            "action": "edit",
            "revision": 2,
            "acceptance": [{"kind": "command_exit_zero", "path": ".", "command": "echo ok"}],
        }
    )
    assert valid_edit.acceptance is not None

    invalid_payloads: list[dict[str, object]] = [
        # 文件类条件只允许用户/API
        {
            "action": "create",
            "objective": OBJECTIVE,
            "acceptance": [{"kind": "file_exists", "path": "result.txt"}],
        },
        {"action": "create", "objective": OBJECTIVE, "acceptance": []},
        # 非 create/edit 动作携带 acceptance
        {
            "action": "complete",
            "revision": 1,
            "acceptance": [{"kind": "command_exit_zero", "path": ".", "command": "echo ok"}],
        },
        # command_exit_zero 缺 command
        {
            "action": "create",
            "objective": OBJECTIVE,
            "acceptance": [{"kind": "command_exit_zero", "path": "."}],
        },
        # timeout_s 越界（由 AcceptanceCondition 校验：1..600）
        {
            "action": "create",
            "objective": OBJECTIVE,
            "acceptance": [
                {"kind": "command_exit_zero", "path": ".", "command": "echo ok", "timeout_s": 0}
            ],
        },
        {
            "action": "create",
            "objective": OBJECTIVE,
            "acceptance": [
                {"kind": "command_exit_zero", "path": ".", "command": "echo ok", "timeout_s": 601}
            ],
        },
        # 模型不能私带审批/来源字段（extra=forbid）
        {"action": "create", "objective": OBJECTIVE, "acceptance_approved": True},
        {"action": "create", "objective": OBJECTIVE, "acceptance_source": "user"},
    ]
    for payload in invalid_payloads:
        with pytest.raises(ValidationError):
            UpdateGoalArgs.model_validate(payload)


def test_update_goal_danger_when_only_escalates_with_acceptance() -> None:
    definitions = {definition.name: definition for definition in build_goal_tools()}
    update = definitions["update_goal"]
    assert update.danger is DangerLevel.READ
    assert update.danger_when is not None
    assert update.danger_when({}) is DangerLevel.READ
    assert update.danger_when({"action": "pause"}) is DangerLevel.READ
    assert update.danger_when({"action": "create", "acceptance": []}) is DangerLevel.READ
    assert update.danger_when({"action": "create", "acceptance": None}) is DangerLevel.READ
    command = [{"kind": "command_exit_zero", "path": ".", "command": "echo ok"}]
    assert update.danger_when({"action": "create", "acceptance": command}) is (
        DangerLevel.DESTRUCTIVE
    )
    assert update.danger_when({"action": "edit", "acceptance": command}) is (
        DangerLevel.DESTRUCTIVE
    )


# —— 9~15：执行器端到端 ——


class RecordingApprover:
    def __init__(self, approved: bool = True) -> None:
        self.approved = approved
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return ApprovalOutcome(approved=self.approved)


async def _service(tmp_path: Path) -> SessionGoalService:
    log = await SessionLog.create(
        JsonlStore(tmp_path / "sessions"),
        FrozenClock(start=datetime(2026, 12, 24, 12, 0, tzinfo=UTC)),
        session_id=new_session_id(),
        cwd=str(tmp_path),
    )
    return SessionGoalService(log)


def _executor(
    tmp_path: Path,
    *,
    approver: RecordingApprover | None = None,
    mode: PermissionMode = PermissionMode.ALLOW,
    full_auto_no_ask: bool = False,
) -> ToolExecutor:
    registry = ToolRegistry()
    registry.extend(build_goal_tools())
    base = Policy(mode=mode)
    authorization = AuthorizationService(
        tmp_path / ".ua" / "authorization.json", SystemClock(), Policy(mode=mode)
    )
    policy = UnifiedAuthorizationPolicy(authorization, session_id=SESSION, base=base)
    executor = ToolExecutor(
        registry,
        policy,
        approver=approver,
        approval_timeout_s=5.0,
        full_auto_no_ask=full_auto_no_ask,
    )
    executor.begin_turn(1)
    return executor


def _ctx(service: SessionGoalService) -> ToolContext:
    return ToolContext(session_id=SESSION, turn=1, step=1, services={"goal": service})


def _create_call(
    command: str = "exit 0", *, call_id: str = "c_goal", timeout_s: int | None = None
) -> ToolCallBlock:
    condition: dict[str, object] = {
        "kind": "command_exit_zero",
        "path": ".",
        "command": command,
    }
    if timeout_s is not None:
        condition["timeout_s"] = timeout_s
    return ToolCallBlock(
        id=call_id,
        name="update_goal",
        arguments={
            "action": "create",
            "objective": OBJECTIVE,
            "acceptance": [condition],
        },
    )


async def test_executor_approved_create_lands_model_approved_acceptance(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path)
    approver = RecordingApprover(approved=True)
    executor = _executor(tmp_path, approver=approver)

    run = await executor.run(_create_call(timeout_s=45), _ctx(service))

    assert not run.outcome.is_error, run.outcome.content
    assert run.execution is ToolExecution.EXECUTED
    assert len(approver.requests) == 1
    request = approver.requests[0]
    assert request.tool == "update_goal"
    assert request.must_confirm is True
    assert request.risk == "R4"
    assert request.danger is DangerLevel.DESTRUCTIVE
    assert request.arguments.get("acceptance") == [
        {"kind": "command_exit_zero", "path": ".", "command": "exit 0", "timeout_s": 45}
    ]
    assert "exit 0" in str(request.arguments)

    goal = service.get()
    assert goal is not None
    assert goal.created_by is GoalOrigin.MODEL
    assert goal.objective == OBJECTIVE
    assert goal.acceptance is not None
    assert goal.acceptance.source == "model:approved"
    assert goal.acceptance.source == MODEL_APPROVED_ACCEPTANCE_SOURCE
    assert goal.acceptance.note == NOTE
    assert goal.acceptance.version == 1
    assert [c.kind for c in goal.acceptance.conditions] == [AcceptanceKind.COMMAND_EXIT_ZERO]
    assert goal.acceptance.conditions[0].command == "exit 0"
    assert goal.acceptance.conditions[0].timeout_s == 45


async def test_executor_without_approver_is_denied_and_goal_unchanged(tmp_path: Path) -> None:
    service = await _service(tmp_path)
    executor = _executor(tmp_path, approver=None)

    run = await executor.run(_create_call(), _ctx(service))

    assert run.outcome.is_error
    assert run.outcome.code == "TOOL_DENIED"
    assert run.execution is ToolExecution.NOT_EXECUTED
    assert service.get() is None


async def test_executor_rejected_approval_leaves_goal_unchanged(tmp_path: Path) -> None:
    service = await _service(tmp_path)
    approver = RecordingApprover(approved=False)
    executor = _executor(tmp_path, approver=approver)

    run = await executor.run(_create_call(), _ctx(service))

    assert run.outcome.is_error
    assert run.outcome.code == "TOOL_DENIED"
    assert run.execution is ToolExecution.NOT_EXECUTED
    assert len(approver.requests) == 1
    assert approver.requests[0].must_confirm is True
    assert service.get() is None


async def test_executor_plain_update_goal_stays_read_without_approver(tmp_path: Path) -> None:
    service = await _service(tmp_path)
    executor = _executor(tmp_path, approver=None)
    call = ToolCallBlock(
        id="c_plain",
        name="update_goal",
        arguments={"action": "create", "objective": OBJECTIVE},
    )

    run = await executor.run(call, _ctx(service))

    assert not run.outcome.is_error, run.outcome.content
    assert run.execution is ToolExecution.EXECUTED
    goal = service.get()
    assert goal is not None
    assert goal.acceptance is None
    assert goal.created_by is GoalOrigin.MODEL


async def test_executor_approved_edit_rejected_when_goal_already_has_acceptance(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path)
    existing = service.apply(
        GoalAction.CREATE,
        objective=OBJECTIVE,
        acceptance=[FILE_EXISTS],
        acceptance_source="user:test",
        acceptance_note="用户设定的验收条件",
        author=GoalOrigin.USER,
    )
    assert existing is not None and existing.acceptance is not None
    approver = RecordingApprover(approved=True)
    executor = _executor(tmp_path, approver=approver)
    call = ToolCallBlock(
        id="c_fill",
        name="update_goal",
        arguments={
            "action": "edit",
            "revision": existing.revision,
            "acceptance": [{"kind": "command_exit_zero", "path": ".", "command": "exit 0"}],
        },
    )

    run = await executor.run(call, _ctx(service))

    assert run.outcome.is_error
    assert run.outcome.code == "GOAL_INVALID"
    assert "目标已有验收条件" in run.outcome.content
    assert len(approver.requests) == 1
    assert approver.requests[0].must_confirm is True
    after = service.get()
    assert after is not None and after.acceptance is not None
    assert after.acceptance.version == 1
    assert after.acceptance.source == "user:test"
    assert [c.kind for c in after.acceptance.conditions] == [AcceptanceKind.FILE_EXISTS]


async def test_approved_acceptance_executes_with_allow_commands_and_fails_closed(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path)
    approver = RecordingApprover(approved=True)
    executor = _executor(tmp_path, approver=approver)

    run = await executor.run(_create_call("exit 0"), _ctx(service))
    assert not run.outcome.is_error, run.outcome.content
    goal = service.get()
    assert goal is not None and goal.acceptance is not None

    allowed = evaluate_acceptance(goal.acceptance, workspace=tmp_path, allow_commands=True)
    assert allowed.passed, allowed.reason

    denied = evaluate_acceptance(goal.acceptance, workspace=tmp_path)
    assert not denied.passed
    assert "只允许来自用户设定的权威目标验收" in denied.reason


async def test_full_auto_and_approval_memory_do_not_bypass_acceptance_approval(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path)
    approver = RecordingApprover(approved=True)
    executor = _executor(tmp_path, approver=approver, full_auto_no_ask=True)

    first = await executor.run(_create_call("exit 0", call_id="c1"), _ctx(service))
    assert not first.outcome.is_error, first.outcome.content
    goal = service.get()
    assert goal is not None

    # 同一 turn 第二次带 acceptance 的调用：即使工具同名、full_auto_no_ask 打开，
    # 也必须重新审批（R4 逐次确认，不被审批记忆复用）。
    second = await executor.run(
        ToolCallBlock(
            id="c2",
            name="update_goal",
            arguments={
                "action": "edit",
                "revision": goal.revision,
                "acceptance": [{"kind": "command_exit_zero", "path": ".", "command": "exit 0"}],
            },
        ),
        _ctx(service),
    )
    assert second.outcome.is_error, "已有验收条件时模型 edit 仍应被拒"
    assert len(approver.requests) == 2, "带 acceptance 的调用每次都要重新审批"
    assert all(request.must_confirm for request in approver.requests)
    assert all(request.risk == "R4" for request in approver.requests)
