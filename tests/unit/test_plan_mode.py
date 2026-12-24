"""P1-B 规划模式（`plan_mode` / `submit_plan`）与执行前闸门。

覆盖：
- `plan/mode` 事件、`plan_mode_of` 投影与 `default_registry()` 注册；
- `plan_mode` 工具三动作、`danger_when`、子代理/缺服务拒绝；
- `submit_plan` 参数模型校验（空/重复/未知依赖/自依赖/超限/自动补 id）；
- `submit_plan` 工具与 `_SubmitPlan` 服务（活动任务写 DAG、无任务仍退出、失败保持规划模式）；
- 施工前闸门：规划模式下写/执行类被拒、READ 与白名单放行、退出后恢复；
- R4 审批端到端：默认 ALLOW 与 `full_auto_no_ask` 下仍逐次确认、不记忆；无审批器/拒绝则
  handler 不执行、计划模式保持。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.bootstrap.runtime_support import _SessionPlanMode, _SubmitPlan
from universal_agent.config.settings import Settings
from universal_agent.kernel.clock import SystemClock
from universal_agent.kernel.errors import ErrorCode
from universal_agent.kernel.execution import ToolExecution
from universal_agent.kernel.ids import new_session_id
from universal_agent.kernel.task import PlanMode, PlanStepStatus
from universal_agent.model.registry import LlmRegistry, ModelSelection
from universal_agent.model.types import ToolCallBlock
from universal_agent.security.contracts import DecisionKind, RiskLevel
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    DangerLevel,
    PermissionMode,
)
from universal_agent.session.events import (
    MESSAGE_EVENT_TYPES,
    SessionEvent,
    SessionEventType,
)
from universal_agent.session.log import SessionLog
from universal_agent.session.projection import default_registry, plan_mode_of
from universal_agent.session.store import JsonlStore
from universal_agent.task.service import UnifiedTaskService
from universal_agent.task.tools.plan_mode import (
    PLAN_MODE_ALLOWED_TOOL_NAMES,
    PLAN_MODE_BLOCK_MESSAGE,
    PlanModeArgs,
    PlanModeControl,
    SubmitPlanArgs,
    SubmitPlanService,
    build_plan_mode_tools,
    tool_allowed_in_plan_mode,
)
from universal_agent.tool.types import ToolContext, ToolDefinition

SELECTION = ModelSelection(provider="fake", model="m")
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
SESSION = "s_plan_mode"


def _plan_event(seq: int, enabled: bool) -> SessionEvent:
    return SessionEvent(
        seq=seq,
        ts=NOW,
        type=SessionEventType.PLAN_MODE,
        data={"enabled": enabled, "source": "model", "turn": 0, "step": 0},
    )


def _definition(name: str) -> ToolDefinition:
    return {item.name: item for item in build_plan_mode_tools()}[name]


def _ctx(services: dict[str, object], *, session_id: str = SESSION) -> ToolContext:
    return ToolContext(session_id=session_id, turn=1, step=1, services=services)


class _FakeControl:
    def __init__(self, enabled: bool = False) -> None:
        self.state = enabled
        self.calls: list[bool] = []

    def enabled(self) -> bool:
        return self.state

    async def set_enabled(self, enabled: bool) -> bool:
        self.calls.append(enabled)
        self.state = enabled
        return self.state


class _FakeSubmitService:
    def __init__(
        self,
        *,
        result: dict[str, Any] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.result = result
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def submit(
        self, *, session_id: str, summary: str, steps: list[dict[str, Any]]
    ) -> dict[str, Any]:
        self.calls.append({"session_id": session_id, "summary": summary, "steps": steps})
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return self.result
        return {"ok": True, "task_id": "t1", "steps": len(steps), "summary": summary}


class _RecordingApprover:
    def __init__(self, approved: bool = True) -> None:
        self.approved = approved
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return ApprovalOutcome(approved=self.approved)


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
    )


async def _runtime(tmp_path: Path) -> Runtime:
    registry = LlmRegistry()
    registry.register(FakeLlm([]), name="fake", make_default=SELECTION)
    return await Runtime.create(_settings(tmp_path), llm=registry)


async def _new_log(tmp_path: Path) -> SessionLog:
    return await SessionLog.create(
        JsonlStore(tmp_path / "sessions"),
        SystemClock(),
        session_id=new_session_id(),
        cwd=str(tmp_path),
    )


def _turn(
    runtime: Runtime,
    log: SessionLog,
    *,
    approver: Any = None,
) -> tuple[Any, dict[str, object], ToolContext]:
    executor, services, _config = runtime._turn_deps(
        log,
        approver=approver,
        permission=None,
        bus=None,
        profile="default",
        tools=None,
        allow_subagents=False,
        max_steps=5,
        config=None,
    )
    executor.begin_turn(1)
    return (
        executor,
        services,
        ToolContext(session_id=str(log.session_id), turn=1, step=1, services=services),
    )


# —— 1~4：事件、投影、控制 ——


def test_plan_mode_of_defaults_false_and_takes_last_event() -> None:
    assert plan_mode_of([]) is False
    assert plan_mode_of([_plan_event(0, True)]) is True
    assert plan_mode_of([_plan_event(0, True), _plan_event(1, False)]) is False
    assert (
        plan_mode_of(
            [
                _plan_event(0, False),
                _plan_event(1, True),
                _plan_event(2, False),
                _plan_event(3, True),
            ]
        )
        is True
    )
    # 非 plan/mode 事件不改变结论（只看最后一条 plan/mode）。
    other = SessionEvent(seq=4, ts=NOW, type=SessionEventType.TURN_START, data={})
    assert plan_mode_of([_plan_event(0, True), other]) is True
    assert plan_mode_of([_plan_event(0, False), other]) is False


def test_default_registry_registers_plan_mode_projection() -> None:
    assert "plan_mode" in default_registry().names
    assert default_registry().compute("plan_mode", [_plan_event(0, True)]) is True
    assert default_registry().compute("plan_mode", [_plan_event(0, False)]) is False
    assert default_registry().compute("plan_mode", []) is False


async def test_log_plan_mode_writes_control_event_and_persists(tmp_path: Path) -> None:
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(
        store, SystemClock(), session_id=new_session_id(), cwd=str(tmp_path)
    )
    assert SessionEventType.PLAN_MODE.value == "plan/mode"
    assert SessionEventType.PLAN_MODE not in MESSAGE_EVENT_TYPES
    event = log.plan_mode(enabled=True, source="model", turn=2, step=3)
    assert event.type is SessionEventType.PLAN_MODE
    assert event.data == {"enabled": True, "source": "model", "turn": 2, "step": 3}
    await log.flush()
    reloaded = await SessionLog.load(store, SystemClock(), log.session_id)
    assert reloaded.events[-1].data == event.data
    assert plan_mode_of(reloaded.events) is True


async def test_session_plan_mode_control_reads_and_persists(tmp_path: Path) -> None:
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(
        store, SystemClock(), session_id=new_session_id(), cwd=str(tmp_path)
    )
    control = _SessionPlanMode(log)
    assert isinstance(control, PlanModeControl)
    assert control.enabled() is False
    assert await control.set_enabled(True) is True
    assert control.enabled() is True
    assert await control.set_enabled(False) is False
    reloaded = await SessionLog.load(store, SystemClock(), log.session_id)
    assert plan_mode_of(reloaded.events) is False
    payloads = [
        dict(item.data) for item in reloaded.events if item.type is SessionEventType.PLAN_MODE
    ]
    assert [item["enabled"] for item in payloads] == [True, False]
    assert [item["source"] for item in payloads] == ["model", "model"]


# —— 5~8：plan_mode 工具 ——


def test_plan_mode_tool_definition_contract_and_danger_when() -> None:
    definitions = {item.name: item for item in build_plan_mode_tools()}
    assert set(definitions) == {"plan_mode", "submit_plan"}
    plan_mode = definitions["plan_mode"]
    assert plan_mode.danger is DangerLevel.READ
    assert plan_mode.danger_when is not None
    assert plan_mode.danger_when({"action": "status"}) is DangerLevel.READ
    assert plan_mode.danger_when({}) is DangerLevel.READ
    assert plan_mode.danger_when({"action": "enter"}) is DangerLevel.WRITE
    assert plan_mode.danger_when({"action": "exit"}) is DangerLevel.WRITE
    assert plan_mode.category == "planning"
    assert plan_mode.priority == 7
    assert plan_mode.always_visible is False
    assert plan_mode.concurrency_safe is False
    assert plan_mode.timeout_s == 15.0
    assert PlanModeArgs().action == "status"
    with pytest.raises(ValidationError):
        PlanModeArgs.model_validate({"action": "pause"})


async def test_plan_mode_tool_status_reports_current_state() -> None:
    handler = _definition("plan_mode").handler
    off = _FakeControl(False)
    result = await handler(_ctx({"plan_mode": off}), PlanModeArgs())
    assert not result.is_error
    assert result.value == {"enabled": False}
    assert "当前不在规划模式" in result.content
    on = _FakeControl(True)
    result = await handler(_ctx({"plan_mode": on}), PlanModeArgs(action="status"))
    assert not result.is_error
    assert result.value == {"enabled": True}
    assert "当前处于规划模式" in result.content
    assert on.calls == []


async def test_plan_mode_tool_enter_then_exit_updates_control() -> None:
    handler = _definition("plan_mode").handler
    control = _FakeControl(False)
    ctx = _ctx({"plan_mode": control})
    entered = await handler(ctx, PlanModeArgs(action="enter"))
    assert not entered.is_error
    assert entered.value == {"enabled": True}
    assert control.calls == [True]
    assert "规划模式已开启" in entered.content
    assert "submit_plan" in entered.content
    exited = await handler(ctx, PlanModeArgs(action="exit"))
    assert not exited.is_error
    assert exited.value == {"enabled": False}
    assert control.calls == [True, False]
    assert "已退出规划模式" in exited.content


async def test_plan_mode_tool_blocks_missing_service_and_subagent() -> None:
    handler = _definition("plan_mode").handler
    missing = await handler(_ctx({}), PlanModeArgs(action="enter"))
    assert missing.is_error
    assert missing.code == str(ErrorCode.TOOL_BLOCKED)
    control = _FakeControl(False)
    blocked = await handler(
        _ctx({"plan_mode": control, "is_subagent": True}), PlanModeArgs(action="enter")
    )
    assert blocked.is_error
    assert blocked.code == str(ErrorCode.TOOL_BLOCKED)
    assert "子代理" in blocked.content
    assert control.calls == []


# —— 9~11：submit_plan 参数模型 ——


def test_submit_plan_args_fill_ids_and_keep_explicit_ids() -> None:
    filled = SubmitPlanArgs.model_validate(
        {
            "summary": "先读后写",
            "steps": [{"title": "读"}, {"title": "写", "depends_on": ["s1"]}],
        }
    )
    assert [step.id for step in filled.steps] == ["s1", "s2"]
    assert filled.steps[0].depends_on == []
    assert filled.steps[1].depends_on == ["s1"]
    explicit = SubmitPlanArgs.model_validate(
        {
            "summary": "显式 id",
            "steps": [
                {"id": "read_code", "title": "读代码"},
                {"id": "write-report", "title": "写报告", "depends_on": ["read_code"]},
            ],
        }
    )
    assert [step.id for step in explicit.steps] == ["read_code", "write-report"]


@pytest.mark.parametrize(
    ("steps", "needle"),
    [
        ([], None),
        ([{"title": "x"}] * 31, None),
        ([{"title": ""}], None),
        ([{"id": "a", "title": "x"}, {"id": "a", "title": "y"}], "不能重复"),
        ([{"id": "a", "title": "x", "depends_on": ["missing"]}], "不存在"),
        ([{"id": "a", "title": "x", "depends_on": ["a"]}], "不能依赖自身"),
        ([{"id": "bad id", "title": "x"}], "字母、数字"),
        ([{"id": "x" * 65, "title": "x"}], None),
    ],
)
def test_submit_plan_args_rejects_invalid_steps(
    steps: list[dict[str, Any]], needle: str | None
) -> None:
    with pytest.raises(ValidationError) as caught:
        SubmitPlanArgs.model_validate({"summary": "计划", "steps": steps})
    if needle is not None:
        assert needle in str(caught.value)


def test_submit_plan_args_rejects_blank_summary_and_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        SubmitPlanArgs.model_validate({"summary": "", "steps": [{"title": "x"}]})
    with pytest.raises(ValidationError):
        SubmitPlanArgs.model_validate(
            {"summary": "计划", "steps": [{"title": "x"}], "approved": True}
        )
    with pytest.raises(ValidationError):
        SubmitPlanArgs.model_validate(
            {"summary": "计划", "steps": [{"title": "x", "approved": True}]}
        )


# —— 12~16：submit_plan 工具与服务 ——


def test_submit_plan_definition_is_static_r4_destructive() -> None:
    definition = _definition("submit_plan")
    assert definition.danger is DangerLevel.DESTRUCTIVE
    assert definition.category == "planning"
    assert definition.priority == 7
    assert definition.always_visible is False
    assert definition.concurrency_safe is False
    assert definition.timeout_s == 60.0
    assert "approved" not in definition.args_model.model_fields


async def test_submit_plan_tool_passes_steps_and_reports_approved() -> None:
    handler = _definition("submit_plan").handler
    service = _FakeSubmitService(
        result={"ok": True, "task_id": "t1", "steps": 2, "summary": "先读后写"}
    )
    args = SubmitPlanArgs.model_validate(
        {
            "summary": "先读后写",
            "steps": [{"title": "读"}, {"title": "写", "depends_on": ["s1"]}],
        }
    )
    result = await handler(_ctx({"submit_plan": service}, session_id="s-1"), args)
    assert not result.is_error
    assert result.value == {
        "approved": True,
        "ok": True,
        "task_id": "t1",
        "steps": 2,
        "plan_mode": False,
        "summary": "先读后写",
    }
    assert "已获批准" in result.content
    assert "退出规划模式" in result.content
    assert service.calls == [
        {
            "session_id": "s-1",
            "summary": "先读后写",
            "steps": [
                {"id": "s1", "title": "读", "depends_on": []},
                {"id": "s2", "title": "写", "depends_on": ["s1"]},
            ],
        }
    ]


async def test_submit_plan_tool_reports_when_no_active_task() -> None:
    handler = _definition("submit_plan").handler
    service = _FakeSubmitService(
        result={"ok": True, "task_id": None, "steps": 1, "summary": "只读检查"}
    )
    result = await handler(
        _ctx({"submit_plan": service}),
        SubmitPlanArgs.model_validate({"summary": "只读检查", "steps": [{"title": "检查"}]}),
    )
    assert not result.is_error
    assert result.value["task_id"] is None
    assert result.value["plan_mode"] is False
    assert "没有活动任务" in result.content


async def test_submit_plan_tool_reports_rejected_plan_and_keeps_plan_mode() -> None:
    handler = _definition("submit_plan").handler
    service = _FakeSubmitService(
        result={"ok": False, "error": "TASK_INVALID_PLAN: cycle detected at 'a'"}
    )
    result = await handler(
        _ctx({"submit_plan": service}),
        SubmitPlanArgs.model_validate({"summary": "计划", "steps": [{"title": "a"}]}),
    )
    assert result.is_error
    assert result.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert result.value == {"approved": True, "ok": False, "plan_mode": True}
    assert "计划未被接受" in result.content
    assert "仍处于规划模式" in result.content
    assert "cycle detected" in result.content


async def test_submit_plan_tool_blocks_missing_service_and_subagent() -> None:
    handler = _definition("submit_plan").handler
    args = SubmitPlanArgs.model_validate({"summary": "计划", "steps": [{"title": "a"}]})
    missing = await handler(_ctx({}), args)
    assert missing.is_error
    assert missing.code == str(ErrorCode.TOOL_BLOCKED)
    service = _FakeSubmitService()
    subagent = await handler(_ctx({"submit_plan": service, "is_subagent": True}), args)
    assert subagent.is_error
    assert subagent.code == str(ErrorCode.TOOL_BLOCKED)
    assert "子代理" in subagent.content
    assert service.calls == []


async def test_submit_plan_tool_turns_service_exception_into_failure() -> None:
    handler = _definition("submit_plan").handler
    service = _FakeSubmitService(error=RuntimeError("disk full"))
    result = await handler(
        _ctx({"submit_plan": service}),
        SubmitPlanArgs.model_validate({"summary": "计划", "steps": [{"title": "a"}]}),
    )
    assert result.is_error
    assert result.code == str(ErrorCode.TOOL_FAILED)
    assert "disk full" in result.content
    assert result.value == {"approved": True, "ok": False, "plan_mode": True}


async def test_submit_plan_service_writes_dag_and_exits_plan_mode(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    session_id = str(log.session_id)
    tasks = UnifiedTaskService(tmp_path / "tasks.json", clock=SystemClock())
    tasks.create("t1", "任务", "目标", session_id=session_id)
    await _SessionPlanMode(log).set_enabled(True)
    service = _SubmitPlan(log, tasks)
    assert isinstance(service, SubmitPlanService)
    result = await service.submit(
        session_id=session_id,
        summary="先读后写",
        steps=[
            {"id": "s1", "title": "读"},
            {"id": "s2", "title": "写", "depends_on": ["s1"]},
        ],
    )
    assert result == {
        "ok": True,
        "task_id": "t1",
        "steps": 2,
        "plan_mode": False,
        "summary": "先读后写",
    }
    task = tasks.get("t1")
    assert task.plan.mode is PlanMode.DAG
    assert [(step.id, step.title, step.depends_on) for step in task.plan.steps] == [
        ("s1", "读", ()),
        ("s2", "写", ("s1",)),
    ]
    assert all(step.status is PlanStepStatus.PENDING for step in task.plan.steps)
    assert plan_mode_of(log.events) is False
    reloaded = await SessionLog.load(
        JsonlStore(tmp_path / "sessions"), SystemClock(), log.session_id
    )
    assert plan_mode_of(reloaded.events) is False


async def test_submit_plan_service_chooses_lightweight_or_direct_mode(tmp_path: Path) -> None:
    log_a = await _new_log(tmp_path)
    sid_a = str(log_a.session_id)
    tasks = UnifiedTaskService(tmp_path / "tasks.json", clock=SystemClock())
    tasks.create("ta", "独立两步骤", "目标", session_id=sid_a)
    await _SessionPlanMode(log_a).set_enabled(True)
    result_a = await _SubmitPlan(log_a, tasks).submit(
        session_id=sid_a,
        summary="两件独立的事",
        steps=[{"id": "a", "title": "A"}, {"id": "b", "title": "B"}],
    )
    assert result_a["ok"] is True
    assert tasks.get("ta").plan.mode is PlanMode.LIGHTWEIGHT

    log_b = await _new_log(tmp_path)
    sid_b = str(log_b.session_id)
    tasks.create("tb", "单步骤", "目标", session_id=sid_b)
    await _SessionPlanMode(log_b).set_enabled(True)
    result_b = await _SubmitPlan(log_b, tasks).submit(
        session_id=sid_b,
        summary="一步到位",
        steps=[{"id": "only", "title": "唯一一步"}],
    )
    assert result_b["ok"] is True
    assert tasks.get("tb").plan.mode is PlanMode.DIRECT


async def test_submit_plan_service_keeps_plan_mode_when_dag_invalid(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    session_id = str(log.session_id)
    tasks = UnifiedTaskService(tmp_path / "tasks.json", clock=SystemClock())
    tasks.create("t1", "任务", "目标", session_id=session_id)
    await _SessionPlanMode(log).set_enabled(True)
    result = await _SubmitPlan(log, tasks).submit(
        session_id=session_id,
        summary="有环计划",
        steps=[
            {"id": "a", "title": "A", "depends_on": ["b"]},
            {"id": "b", "title": "B", "depends_on": ["a"]},
        ],
    )
    assert result["ok"] is False
    assert "cycle detected" in str(result["error"])
    assert result["plan_mode"] is True
    assert tasks.get("t1").plan.steps == ()
    assert plan_mode_of(log.events) is True


async def test_submit_plan_service_without_active_task_still_exits(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    session_id = str(log.session_id)
    tasks = UnifiedTaskService(tmp_path / "tasks.json", clock=SystemClock())
    # 其它会话的任务不属于本会话：不写它的 DAG。
    tasks.create("other", "别人的任务", "目标", session_id="s_other")
    await _SessionPlanMode(log).set_enabled(True)
    result = await _SubmitPlan(log, tasks).submit(
        session_id=session_id,
        summary="只说明思路",
        steps=[{"id": "s1", "title": "只读探索"}],
    )
    assert result["ok"] is True
    assert result["task_id"] is None
    assert result["steps"] == 1
    assert plan_mode_of(log.events) is False
    assert tasks.get("other").plan.steps == ()


# —— 17~18：闸门纯函数与真实执行器 ——


def test_plan_mode_gate_allow_matrix_and_block_message() -> None:
    assert PLAN_MODE_ALLOWED_TOOL_NAMES == frozenset(
        {"plan_mode", "submit_plan", "ask_user", "todo_write", "task_plan", "task_status"}
    )
    for name in sorted(PLAN_MODE_ALLOWED_TOOL_NAMES):
        assert tool_allowed_in_plan_mode(name, None) is True
        assert tool_allowed_in_plan_mode(name, DangerLevel.WRITE) is True
    for name in ("read_file", "grep", "glob", "get_goal", "read_image", "task_list"):
        assert tool_allowed_in_plan_mode(name, DangerLevel.READ) is True
    for name in (
        "write_file",
        "edit_file",
        "delete_path",
        "shell",
        "exec_argv",
        "propose_patch",
        "apply_change",
        "revert_change",
        "task",
        "session_send",
    ):
        assert tool_allowed_in_plan_mode(name, DangerLevel.WRITE) is False
        assert tool_allowed_in_plan_mode(name, DangerLevel.EXEC) is False
        assert tool_allowed_in_plan_mode(name, DangerLevel.DESTRUCTIVE) is False
    assert tool_allowed_in_plan_mode("unknown_tool", None) is False
    assert PLAN_MODE_BLOCK_MESSAGE.startswith("当前处于规划模式（plan_mode）")
    assert "submit_plan" in PLAN_MODE_BLOCK_MESSAGE
    assert "退出规划模式" in PLAN_MODE_BLOCK_MESSAGE


async def test_runtime_gate_blocks_write_and_exec_tools_in_plan_mode(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    try:
        log = await runtime.new_session(title="plan-gate")
        sid = str(log.session_id)
        executor, _services, ctx = _turn(runtime, log)
        # 非规划模式：写工具可执行。
        free = await executor.run(
            ToolCallBlock(
                id="w0", name="write_file", arguments={"path": "free.txt", "content": "ok"}
            ),
            ctx,
        )
        assert not free.outcome.is_error, free.outcome.content
        entered = await executor.run(
            ToolCallBlock(id="p1", name="plan_mode", arguments={"action": "enter"}), ctx
        )
        assert not entered.outcome.is_error
        assert entered.outcome.value == {"enabled": True}
        assert plan_mode_of(log.events) is True

        blocked_calls = [
            ("write_file", {"path": "blocked.txt", "content": "x"}),
            ("edit_file", {"path": "free.txt", "old_string": "ok", "new_string": "no"}),
            ("delete_path", {"path": "free.txt"}),
            ("shell", {"command": "echo blocked"}),
            ("task", {"description": "子任务", "prompt": "做点事"}),
            ("session_send", {"session_id": sid, "message": "hello"}),
        ]
        for index, (tool, arguments) in enumerate(blocked_calls):
            run = await executor.run(
                ToolCallBlock(id=f"b{index}", name=tool, arguments=arguments), ctx
            )
            assert run.outcome.is_error, tool
            assert run.outcome.code == "TOOL_DENIED", (tool, run.outcome.code)
            assert run.execution is ToolExecution.NOT_EXECUTED, tool
            assert PLAN_MODE_BLOCK_MESSAGE in run.outcome.content, tool
        assert not (tmp_path / "blocked.txt").exists()
        assert (tmp_path / "free.txt").read_text(encoding="utf-8") == "ok"

        status = await executor.run(
            ToolCallBlock(id="ps", name="plan_mode", arguments={"action": "status"}), ctx
        )
        assert not status.outcome.is_error
        assert status.outcome.value == {"enabled": True}
        read = await executor.run(
            ToolCallBlock(id="r1", name="read_file", arguments={"path": "free.txt"}), ctx
        )
        assert not read.outcome.is_error, read.outcome.content
        todo = await executor.run(
            ToolCallBlock(
                id="t1",
                name="todo_write",
                arguments={"todos": [{"content": "读代码", "status": "pending"}]},
            ),
            ctx,
        )
        assert not todo.outcome.is_error, todo.outcome.content

        exited = await executor.run(
            ToolCallBlock(id="p2", name="plan_mode", arguments={"action": "exit"}), ctx
        )
        assert not exited.outcome.is_error
        assert exited.outcome.value == {"enabled": False}
        resumed = await executor.run(
            ToolCallBlock(
                id="w2", name="write_file", arguments={"path": "after.txt", "content": "ok"}
            ),
            ctx,
        )
        assert not resumed.outcome.is_error, resumed.outcome.content
        assert (tmp_path / "after.txt").read_text(encoding="utf-8") == "ok"
    finally:
        await runtime.close()


# —— 19~20：R4 审批端到端 ——


async def test_runtime_submit_plan_requires_r4_and_writes_dag_after_approval(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path)
    try:
        log = await runtime.new_session(title="plan-submit")
        sid = str(log.session_id)
        runtime.unified_tasks.create("t1", "任务", "目标", session_id=sid)
        approver = _RecordingApprover(approved=True)
        executor, _services, ctx = _turn(runtime, log, approver=approver)
        await executor.run(
            ToolCallBlock(id="p1", name="plan_mode", arguments={"action": "enter"}), ctx
        )
        plan_args = {
            "summary": "先读后写",
            "steps": [{"title": "读"}, {"id": "w", "title": "写", "depends_on": ["s1"]}],
        }
        # 即使默认 ALLOW（且 full_auto_no_ask 默认开启），R4 仍必须逐次确认、不记忆。
        assert runtime.settings.full_auto_no_ask is True
        peek = runtime.authorization.peek_decide(
            "submit_plan",
            plan_args,
            DangerLevel.DESTRUCTIVE,
            session_id=sid,
            subject="user",
            mode=PermissionMode.ALLOW,
        )
        assert peek.kind is DecisionKind.ASK
        assert peek.risk is RiskLevel.R4
        assert peek.must_confirm is True
        assert peek.remember is False

        run = await executor.run(
            ToolCallBlock(id="c1", name="submit_plan", arguments=plan_args), ctx
        )
        assert not run.outcome.is_error, run.outcome.content
        assert run.outcome.value == {
            "approved": True,
            "ok": True,
            "task_id": "t1",
            "steps": 2,
            "plan_mode": False,
            "summary": "先读后写",
        }
        assert len(approver.requests) == 1
        request = approver.requests[0]
        assert request.tool == "submit_plan"
        assert request.risk == "R4"
        assert request.must_confirm is True
        assert request.danger is DangerLevel.DESTRUCTIVE
        assert request.arguments["steps"] == plan_args["steps"]
        task = runtime.unified_tasks.get("t1")
        assert task.plan.mode is PlanMode.DAG
        assert [(step.id, step.title, step.depends_on) for step in task.plan.steps] == [
            ("s1", "读", ()),
            ("w", "写", ("s1",)),
        ]
        assert plan_mode_of(log.events) is False

        # 批准后写工具恢复可用。
        write = await executor.run(
            ToolCallBlock(
                id="w1", name="write_file", arguments={"path": "after.txt", "content": "ok"}
            ),
            ctx,
        )
        assert not write.outcome.is_error, write.outcome.content

        # 再次提交仍须重新审批（不记忆、不因上次批准放行）。
        await executor.run(
            ToolCallBlock(id="p2", name="plan_mode", arguments={"action": "enter"}), ctx
        )
        second = await executor.run(
            ToolCallBlock(
                id="c2",
                name="submit_plan",
                arguments={"summary": "第二轮计划", "steps": [{"title": "复核"}]},
            ),
            ctx,
        )
        assert not second.outcome.is_error, second.outcome.content
        assert len(approver.requests) == 2
        assert all(item.must_confirm is True and item.risk == "R4" for item in approver.requests)
    finally:
        await runtime.close()


@pytest.mark.parametrize("approval", ["missing", "rejected"])
async def test_runtime_submit_plan_without_approval_denied_and_keeps_plan_mode(
    tmp_path: Path, approval: str
) -> None:
    runtime = await _runtime(tmp_path)
    try:
        log = await runtime.new_session(title="plan-denied")
        sid = str(log.session_id)
        runtime.unified_tasks.create("t1", "任务", "目标", session_id=sid)
        approver = None if approval == "missing" else _RecordingApprover(approved=False)
        executor, _services, ctx = _turn(runtime, log, approver=approver)
        await executor.run(
            ToolCallBlock(id="p1", name="plan_mode", arguments={"action": "enter"}), ctx
        )
        run = await executor.run(
            ToolCallBlock(
                id="c1",
                name="submit_plan",
                arguments={"summary": "计划", "steps": [{"title": "读"}]},
            ),
            ctx,
        )
        assert run.outcome.is_error
        assert run.outcome.code == "TOOL_DENIED"
        assert run.execution is ToolExecution.NOT_EXECUTED
        assert plan_mode_of(log.events) is True
        assert runtime.unified_tasks.get("t1").plan.steps == ()
        if approver is not None:
            assert len(approver.requests) == 1
            assert approver.requests[0].must_confirm is True
            assert approver.requests[0].risk == "R4"
    finally:
        await runtime.close()
