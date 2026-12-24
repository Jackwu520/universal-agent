"""P1-C2 `orchestration_*` 工具面测试：契约、危险等级、参数校验、拦截与失败码映射。

安全口径：
- `orchestration_plan` 静态 `DESTRUCTIVE`（R4，不记忆）；`orchestration_status` READ；
  `orchestration_control` 基础 WRITE + `danger_when`（start/retry/resume → EXEC，其余 WRITE）；
  `orchestration_report` WRITE；
- plan/status/control 对子代理 `TOOL_BLOCKED`；report 不拦子代理；
- 服务缺失 / 不满足 Protocol → `TOOL_BLOCKED`；
- 服务失败码固定映射，异常 / 非 dict 返回收敛为 `TOOL_FAILED`，绝不向 loop 抛。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel
from universal_agent.subagent.tools import SubagentRequest
from universal_agent.task.tools.orchestration import (
    BatchSpec,
    OrchestrationControlArgs,
    OrchestrationPlanArgs,
    OrchestrationPolicy,
    OrchestrationReportArgs,
    OrchestrationStatusArgs,
    build_orchestration_tools,
)
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome

SESSION = "s_orch_tools"


class _FakeService:
    """满足 `OrchestrationServiceLike` 形状：记录调用参数，按方法名返回预设结果或抛错。"""

    def __init__(
        self,
        responses: dict[str, Any] | None = None,
        errors: dict[str, Exception] | None = None,
    ) -> None:
        self.responses = responses or {}
        self.errors = errors or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _resolve(self, name: str, kwargs: dict[str, Any]) -> Any:
        self.calls.append((name, kwargs))
        error = self.errors.get(name)
        if error is not None:
            raise error
        if name in self.responses:
            return self.responses[name]
        return {"ok": False, "code": "failed", "error": "未配置响应"}

    async def plan(self, **kwargs: Any) -> Any:
        return self._resolve("plan", kwargs)

    def status(self, **kwargs: Any) -> Any:
        return self._resolve("status", kwargs)

    async def control(self, **kwargs: Any) -> Any:
        return self._resolve("control", kwargs)

    async def report(self, **kwargs: Any) -> Any:
        return self._resolve("report", kwargs)


def _definitions() -> dict[str, ToolDefinition]:
    return {item.name: item for item in build_orchestration_tools()}


def _ctx(services: dict[str, object], *, session_id: str = SESSION) -> ToolContext:
    return ToolContext(session_id=session_id, turn=1, step=1, services=services)


async def _call(
    name: str,
    payload: dict[str, Any],
    services: dict[str, object],
    *,
    session_id: str = SESSION,
) -> ToolOutcome:
    definition = _definitions()[name]
    args = definition.args_model.model_validate(payload)
    return await definition.handler(_ctx(services, session_id=session_id), args)


def _plan_payload() -> dict[str, Any]:
    return {
        "title": "重构",
        "goal": "先改 a 再改 b",
        "batches": [
            {"id": "b1", "title": "改 a", "spec": "改 a", "owns": ["src/a/**"]},
            {"title": "改 b", "spec": "改 b", "depends_on": ["b1"]},
        ],
        "policy": {"max_parallel": 2, "max_attempts": 2, "auto_run": False},
    }


def _huge_status_payload() -> dict[str, Any]:
    return {
        "ok": True,
        "orchestration_id": "orch_1",
        "task_id": "orch-task-1",
        "status": "failed",
        "task_status": "blocked",
        "title": "长文本",
        "policy": {"max_parallel": 2},
        "batches": [],
        "last_error": "错" * 50_000,
    }


# —— 定义契约 ——


def test_tool_definitions_contract() -> None:
    tools = build_orchestration_tools()
    assert [item.name for item in tools] == [
        "orchestration_plan",
        "orchestration_status",
        "orchestration_control",
        "orchestration_report",
    ]
    by_name = _definitions()
    expected_args: dict[str, type[Any]] = {
        "orchestration_plan": OrchestrationPlanArgs,
        "orchestration_status": OrchestrationStatusArgs,
        "orchestration_control": OrchestrationControlArgs,
        "orchestration_report": OrchestrationReportArgs,
    }
    expected_timeouts = {
        "orchestration_plan": 60.0,
        "orchestration_status": 30.0,
        "orchestration_control": 60.0,
        "orchestration_report": 30.0,
    }
    expected_safe = {
        "orchestration_plan": False,
        "orchestration_status": True,
        "orchestration_control": False,
        "orchestration_report": False,
    }
    for name, definition in by_name.items():
        assert definition.category == "orchestration"
        assert definition.priority == 8
        assert definition.always_visible is False
        assert definition.timeout_s == expected_timeouts[name]
        assert definition.concurrency_safe is expected_safe[name]
        assert definition.args_model is expected_args[name]
        assert definition.handler is not None
        assert definition.description


def test_static_danger_levels_and_danger_when() -> None:
    by_name = _definitions()
    plan = by_name["orchestration_plan"]
    status = by_name["orchestration_status"]
    control = by_name["orchestration_control"]
    report = by_name["orchestration_report"]
    assert plan.danger is DangerLevel.DESTRUCTIVE
    assert plan.danger_when is None
    assert "R4" in plan.description
    assert status.danger is DangerLevel.READ
    assert status.danger_when is None
    assert control.danger is DangerLevel.WRITE
    assert control.danger_when is not None
    assert report.danger is DangerLevel.WRITE
    assert report.danger_when is None


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("start", DangerLevel.EXEC),
        ("retry", DangerLevel.EXEC),
        ("resume", DangerLevel.EXEC),
        ("pause", DangerLevel.WRITE),
        ("stop", DangerLevel.WRITE),
        ("skip", DangerLevel.WRITE),
        ("update_batch", DangerLevel.WRITE),
        ("answer", DangerLevel.WRITE),
        ("resolve_arbitration", DangerLevel.WRITE),
        ("bogus", DangerLevel.WRITE),
        ("", DangerLevel.WRITE),
    ],
)
def test_control_danger_when_maps_action(action: str, expected: DangerLevel) -> None:
    danger_when = _definitions()["orchestration_control"].danger_when
    assert danger_when is not None
    assert danger_when({"action": action}) is expected


def test_control_danger_when_missing_or_non_string_is_write_fail_safe() -> None:
    danger_when = _definitions()["orchestration_control"].danger_when
    assert danger_when is not None
    assert danger_when({}) is DangerLevel.WRITE
    assert danger_when({"action": None}) is DangerLevel.WRITE
    assert danger_when({"action": 3}) is DangerLevel.WRITE
    assert danger_when({"action": ["start"]}) is DangerLevel.WRITE


# —— 参数模型校验 ——


def test_plan_args_defaults_and_autofilled_ids() -> None:
    args = OrchestrationPlanArgs.model_validate(
        {"title": "编排", "goal": "目标", "batches": [{"title": "一", "spec": "做一"}]}
    )
    assert args.policy == OrchestrationPolicy(max_parallel=2, max_attempts=2, auto_run=False)
    assert [batch.id for batch in args.batches] == ["b1"]
    assert args.batches[0].owns == []
    assert args.batches[0].depends_on == []

    explicit = OrchestrationPlanArgs.model_validate(
        {
            "title": "编排",
            "goal": "目标",
            "batches": [
                {"id": "first", "title": "一", "spec": "s"},
                {"title": "二", "spec": "s", "depends_on": ["first"]},
            ],
            "policy": {"max_parallel": 4, "max_attempts": 1, "auto_run": True},
        }
    )
    assert [batch.id for batch in explicit.batches] == ["first", "b2"]
    assert explicit.policy.max_parallel == 4
    assert explicit.policy.max_attempts == 1
    assert explicit.policy.auto_run is True
    assert OrchestrationPolicy().max_parallel == 2
    assert OrchestrationPolicy().max_attempts == 2


def test_plan_args_reject_empty_excess_and_out_of_range_fields() -> None:
    with pytest.raises(ValidationError):
        OrchestrationPlanArgs.model_validate({"title": "t", "goal": "g", "batches": []})
    too_many = {
        "title": "t",
        "goal": "g",
        "batches": [{"title": f"t{i}", "spec": "s"} for i in range(13)],
    }
    with pytest.raises(ValidationError):
        OrchestrationPlanArgs.model_validate(too_many)
    with pytest.raises(ValidationError):
        OrchestrationPlanArgs.model_validate(
            {"title": "", "goal": "g", "batches": [{"title": "a", "spec": "s"}]}
        )
    with pytest.raises(ValidationError):
        OrchestrationPlanArgs.model_validate(
            {"title": "t", "goal": "g", "batches": [{"title": "a", "spec": ""}]}
        )
    with pytest.raises(ValidationError):
        OrchestrationPlanArgs.model_validate(
            {
                "title": "t",
                "goal": "g",
                "batches": [{"title": "a", "spec": "s"}],
                "policy": {"max_parallel": 5},
            }
        )
    with pytest.raises(ValidationError):
        OrchestrationPlanArgs.model_validate(
            {
                "title": "t",
                "goal": "g",
                "batches": [{"title": "a", "spec": "s"}],
                "policy": {"max_attempts": 3},
            }
        )
    with pytest.raises(ValidationError):
        OrchestrationPlanArgs.model_validate(
            {"title": "t", "goal": "g", "batches": [{"title": "a", "spec": "s", "x": 1}]}
        )
    with pytest.raises(ValidationError):
        BatchSpec.model_validate({"id": "bad id!", "title": "a", "spec": "s"})


def test_plan_args_reject_unknown_self_duplicate_and_cycle_dependencies() -> None:
    with pytest.raises(ValidationError, match="不存在的批次"):
        OrchestrationPlanArgs.model_validate(
            {
                "title": "t",
                "goal": "g",
                "batches": [{"id": "a", "title": "a", "spec": "s", "depends_on": ["ghost"]}],
            }
        )
    with pytest.raises(ValidationError, match="不能依赖自身"):
        OrchestrationPlanArgs.model_validate(
            {
                "title": "t",
                "goal": "g",
                "batches": [{"id": "a", "title": "a", "spec": "s", "depends_on": ["a"]}],
            }
        )
    with pytest.raises(ValidationError, match="不能重复"):
        OrchestrationPlanArgs.model_validate(
            {
                "title": "t",
                "goal": "g",
                "batches": [
                    {"id": "a", "title": "一", "spec": "s"},
                    {"id": "a", "title": "二", "spec": "s"},
                ],
            }
        )
    with pytest.raises(ValidationError, match="成环"):
        OrchestrationPlanArgs.model_validate(
            {
                "title": "t",
                "goal": "g",
                "batches": [
                    {"id": "a", "title": "一", "spec": "s", "depends_on": ["b"]},
                    {"id": "b", "title": "二", "spec": "s", "depends_on": ["a"]},
                ],
            }
        )


def test_plan_args_reject_overlapping_owns_without_dependency_and_bad_owns() -> None:
    with pytest.raises(ValidationError, match="owns 有交叉"):
        OrchestrationPlanArgs.model_validate(
            {
                "title": "t",
                "goal": "g",
                "batches": [
                    {"id": "a", "title": "一", "spec": "s", "owns": ["src/**"]},
                    {"id": "b", "title": "二", "spec": "s", "owns": ["src/a.py"]},
                ],
            }
        )
    ordered = OrchestrationPlanArgs.model_validate(
        {
            "title": "t",
            "goal": "g",
            "batches": [
                {"id": "a", "title": "一", "spec": "s", "owns": ["src/**"]},
                {"id": "b", "title": "二", "spec": "s", "owns": ["src/a.py"], "depends_on": ["a"]},
            ],
        }
    )
    assert [batch.id for batch in ordered.batches] == ["a", "b"]
    with pytest.raises(ValidationError, match="不能包含"):
        OrchestrationPlanArgs.model_validate(
            {
                "title": "t",
                "goal": "g",
                "batches": [{"id": "a", "title": "一", "spec": "s", "owns": ["../x/**"]}],
            }
        )
    with pytest.raises(ValidationError, match="相对工作区"):
        OrchestrationPlanArgs.model_validate(
            {
                "title": "t",
                "goal": "g",
                "batches": [{"id": "a", "title": "一", "spec": "s", "owns": ["/etc/passwd"]}],
            }
        )
    with pytest.raises(ValidationError):
        OrchestrationPlanArgs.model_validate(
            {
                "title": "t",
                "goal": "g",
                "batches": [{"id": "a", "title": "一", "spec": "s", "owns": ["x" * 201]}],
            }
        )


def test_control_args_validation() -> None:
    defaults = OrchestrationControlArgs.model_validate({"action": "start"})
    assert defaults.orchestration_id == ""
    assert defaults.batch_id == ""
    assert defaults.reason == ""
    for action in (
        "start",
        "pause",
        "resume",
        "stop",
        "retry",
        "skip",
        "update_batch",
        "answer",
        "resolve_arbitration",
    ):
        payload: dict[str, Any] = {"action": action}
        if action == "retry":
            payload["batch_id"] = "b1"
        assert OrchestrationControlArgs.model_validate(payload).action == action
    with pytest.raises(ValidationError, match="batch_id"):
        OrchestrationControlArgs.model_validate({"action": "retry"})
    with pytest.raises(ValidationError, match="batch_id"):
        OrchestrationControlArgs.model_validate({"action": "retry", "batch_id": "   "})
    with pytest.raises(ValidationError):
        OrchestrationControlArgs.model_validate({"action": "bogus"})
    with pytest.raises(ValidationError):
        OrchestrationControlArgs.model_validate({})
    with pytest.raises(ValidationError):
        OrchestrationControlArgs.model_validate({"action": "stop", "reason": "x" * 201})


def test_report_args_validation() -> None:
    defaults = OrchestrationReportArgs.model_validate({"batch_id": "b1"})
    assert defaults.status == "done"
    assert defaults.changed_files == []
    assert defaults.notes == ""
    assert defaults.blocking_issue == ""
    blocked = OrchestrationReportArgs.model_validate(
        {
            "batch_id": "b1",
            "status": "blocked",
            "changed_files": ["src/a.py"],
            "notes": "缺依赖",
            "blocking_issue": "等接口",
        }
    )
    assert blocked.status == "blocked"
    assert blocked.changed_files == ["src/a.py"]
    with pytest.raises(ValidationError):
        OrchestrationReportArgs.model_validate({"batch_id": ""})
    with pytest.raises(ValidationError):
        OrchestrationReportArgs.model_validate({"batch_id": "b1", "status": "failed"})
    with pytest.raises(ValidationError):
        OrchestrationReportArgs.model_validate({"batch_id": "b1", "notes": "x" * 2001})


# —— 拦截 ——


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("orchestration_plan", _plan_payload()),
        ("orchestration_status", {}),
        ("orchestration_control", {"action": "start"}),
    ],
)
async def test_plan_status_control_blocked_for_subagent(name: str, payload: dict[str, Any]) -> None:
    service = _FakeService()
    outcome = await _call(name, payload, {"is_subagent": True, "orchestrations": service})
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_BLOCKED)
    assert outcome.content == "子代理不能创建或控制编排，请在父会话操作"
    assert service.calls == []


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("orchestration_plan", _plan_payload()),
        ("orchestration_status", {}),
        ("orchestration_control", {"action": "start"}),
        ("orchestration_report", {"batch_id": "b1"}),
    ],
)
async def test_missing_or_foreign_service_is_blocked(name: str, payload: dict[str, Any]) -> None:
    for services in ({}, {"orchestrations": object()}, {"orchestrations": None}):
        outcome = await _call(name, payload, services)
        assert outcome.is_error
        assert outcome.code == str(ErrorCode.TOOL_BLOCKED)
        assert "编排服务没有装配" in outcome.content


# —— 成功路径与文案 ——


async def test_plan_success_started_forwards_context(tmp_path: Path) -> None:
    service = _FakeService(
        {
            "plan": {
                "ok": True,
                "orchestration_id": "orch_1",
                "task_id": "orch-task-1",
                "status": "running",
                "batches": ["b1", "b2"],
                "auto_run": True,
                "started": True,
                "policy": {"max_parallel": 2, "max_attempts": 2, "auto_run": True},
                "note": "",
            }
        }
    )

    async def spawner(request: Any, cancel: Any) -> Any:  # pragma: no cover - 只验证透传
        raise AssertionError("handler 不应直接调用 spawner")

    execution = SimpleNamespace(workspace=SimpleNamespace(root=tmp_path))
    ctx = _ctx({"orchestrations": service, "subagent": spawner, "execution": execution})
    definition = _definitions()["orchestration_plan"]
    args = definition.args_model.model_validate(_plan_payload())
    outcome = await definition.handler(ctx, args)
    assert not outcome.is_error
    assert outcome.code is None
    assert isinstance(outcome.value, dict)
    assert outcome.value["ok"] is True
    assert outcome.value["orchestration_id"] == "orch_1"
    assert "已写入任务 DAG" in outcome.content
    assert "task_id=orch-task-1" in outcome.content
    assert "b1、b2" in outcome.content
    assert "后台波次派发已启动" in outcome.content
    assert "orchestration_status" in outcome.content
    assert "\n{" in outcome.content

    assert len(service.calls) == 1
    method, kwargs = service.calls[0]
    assert method == "plan"
    assert kwargs["session_id"] == SESSION
    assert kwargs["workspace"] == str(tmp_path)
    assert kwargs["title"] == "重构"
    assert kwargs["goal"] == "先改 a 再改 b"
    assert [batch["id"] for batch in kwargs["batches"]] == ["b1", "b2"]
    assert kwargs["batches"][1]["spec"] == "改 b"
    assert kwargs["policy"] == {"max_parallel": 2, "max_attempts": 2, "auto_run": False}
    assert kwargs["spawner"] is spawner


async def test_plan_success_not_started_renders_note_and_missing_services() -> None:
    service = _FakeService(
        {
            "plan": {
                "ok": True,
                "orchestration_id": "orch_2",
                "task_id": "orch-task-2",
                "status": "idle",
                "batches": ["b1"],
                "auto_run": True,
                "started": False,
                "note": "auto_run=true 但当前上下文没有可用的子代理派发通道",
            }
        }
    )
    outcome = await _call(
        "orchestration_plan",
        _plan_payload(),
        {"orchestrations": service, "subagent": "not-callable"},
    )
    assert not outcome.is_error
    assert "后台波次派发未启动" in outcome.content
    assert "auto_run=true 但当前上下文没有可用的子代理派发通道" in outcome.content
    assert 'orchestration_control(action="start")' in outcome.content
    kwargs = service.calls[0][1]
    assert kwargs["workspace"] == ""
    assert kwargs["spawner"] is None


async def test_status_success_renders_batches_and_report_summary() -> None:
    payload = {
        "ok": True,
        "orchestration_id": "orch_1",
        "task_id": "orch-task-1",
        "status": "failed",
        "task_status": "blocked",
        "title": "重构",
        "policy": {"max_parallel": 2, "max_attempts": 2, "auto_run": False},
        "batches": [
            {
                "id": "b1",
                "title": "改 a",
                "status": "done",
                "attempts": 2,
                "depends_on": [],
                "owns": ["src/a/**"],
                "session_id": "child-1",
                "report": {"status": "done", "notes": "ok", "out_of_owns": 1},
            },
            {
                "id": "b2",
                "title": "改 b",
                "status": "failed",
                "attempts": 1,
                "depends_on": ["b1"],
                "owns": [],
                "session_id": "",
                "report": None,
            },
        ],
        "last_error": "批次 b2 失败：boom",
    }
    service = _FakeService({"status": payload})
    outcome = await _call(
        "orchestration_status",
        {"orchestration_id": "orch_1"},
        {"orchestrations": service, "is_subagent": False},
        session_id="s_main",
    )
    assert not outcome.is_error
    assert outcome.value == payload
    assert "编排 orch_1「重构」" in outcome.content
    assert "状态 failed" in outcome.content
    assert "任务 orch-task-1（blocked）" in outcome.content
    assert "批次 b1「改 a」：done · 尝试 2 次 · 子会话 child-1" in outcome.content
    assert "上报 done（越界 1 个文件）" in outcome.content
    assert "批次 b2「改 b」：failed · 尝试 1 次" in outcome.content
    assert "最近错误：批次 b2 失败：boom" in outcome.content
    assert service.calls == [("status", {"session_id": "s_main", "orchestration_id": "orch_1"})]


async def test_control_success_text_changed_and_idempotent() -> None:
    changed = _FakeService(
        {
            "control": {
                "ok": True,
                "orchestration_id": "orch_1",
                "status": "running",
                "changed": True,
                "message": "编排驱动已启动：按依赖图分波派发子代理",
            }
        }
    )
    outcome = await _call("orchestration_control", {"action": "start"}, {"orchestrations": changed})
    assert not outcome.is_error
    assert outcome.value["changed"] is True
    assert "action=start 已处理" in outcome.content
    assert "当前状态 running" in outcome.content
    assert "编排驱动已启动" in outcome.content
    assert "幂等" not in outcome.content
    method, kwargs = changed.calls[0]
    assert method == "control"
    assert kwargs["action"] == "start"
    assert kwargs["batch_id"] == ""
    assert kwargs["reason"] == ""
    assert kwargs["spawner"] is None

    same = _FakeService(
        {
            "control": {
                "ok": True,
                "orchestration_id": "orch_1",
                "status": "paused",
                "changed": False,
            }
        }
    )
    outcome = await _call("orchestration_control", {"action": "pause"}, {"orchestrations": same})
    assert not outcome.is_error
    assert "无变化，幂等" in outcome.content
    assert outcome.value["status"] == "paused"


async def test_unsupported_control_action_maps_to_invalid_arguments() -> None:
    service = _FakeService(
        {
            "control": {
                "ok": False,
                "code": "unsupported",
                "error": "orchestration_control 暂不支持 action=skip（MVP 仅支持 start/pause/resume/stop/retry）",
            }
        }
    )
    outcome = await _call("orchestration_control", {"action": "skip"}, {"orchestrations": service})
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "暂不支持 action=skip" in outcome.content
    assert outcome.value == {
        "ok": False,
        "code": str(ErrorCode.TOOL_INVALID_ARGUMENTS),
        "reason": "unsupported",
    }


@pytest.mark.parametrize(
    ("raw_code", "expected"),
    [
        ("conflict", ErrorCode.TOOL_FAILED),
        ("not_found", ErrorCode.TOOL_NOT_FOUND),
        ("denied", ErrorCode.TOOL_DENIED),
        ("blocked", ErrorCode.TOOL_BLOCKED),
        ("invalid", ErrorCode.TOOL_INVALID_ARGUMENTS),
        ("unsupported", ErrorCode.TOOL_INVALID_ARGUMENTS),
        ("failed", ErrorCode.TOOL_FAILED),
        ("something_new", ErrorCode.TOOL_FAILED),
        ("", ErrorCode.TOOL_FAILED),
        (str(ErrorCode.TOOL_DENIED), ErrorCode.TOOL_DENIED),
        (str(ErrorCode.TOOL_NOT_FOUND), ErrorCode.TOOL_NOT_FOUND),
        (str(ErrorCode.TOOL_BLOCKED), ErrorCode.TOOL_BLOCKED),
        (str(ErrorCode.TOOL_FAILED), ErrorCode.TOOL_FAILED),
    ],
)
async def test_failure_codes_map_to_fixed_tool_error_codes(
    raw_code: str, expected: ErrorCode
) -> None:
    service = _FakeService({"status": {"ok": False, "code": raw_code, "error": "服务给出的原因"}})
    outcome = await _call("orchestration_status", {}, {"orchestrations": service})
    assert outcome.is_error
    assert outcome.code == str(expected)
    assert outcome.value == {"ok": False, "code": str(expected), "reason": raw_code}
    assert "服务给出的原因" in outcome.content
    if raw_code:
        assert f"编排操作失败（{raw_code}）" in outcome.content
    else:
        assert "编排操作失败（failed）" in outcome.content


async def test_failure_without_error_text_uses_default_message() -> None:
    service = _FakeService({"status": {"ok": False, "code": "conflict"}})
    outcome = await _call("orchestration_status", {}, {"orchestrations": service})
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert "编排操作失败" in outcome.content
    assert outcome.value == {
        "ok": False,
        "code": str(ErrorCode.TOOL_FAILED),
        "reason": "conflict",
    }


def _handler_cases() -> list[tuple[str, dict[str, Any], str, str]]:
    return [
        (
            "orchestration_plan",
            _plan_payload(),
            "plan",
            "创建编排失败",
        ),
        ("orchestration_status", {}, "status", "查询编排状态失败"),
        (
            "orchestration_control",
            {"action": "pause"},
            "control",
            "编排控制失败",
        ),
        ("orchestration_report", {"batch_id": "b1"}, "report", "上报编排批次失败"),
    ]


@pytest.mark.parametrize(("name", "payload", "method", "prefix"), _handler_cases())
async def test_service_exception_collapses_to_tool_failed(
    name: str, payload: dict[str, Any], method: str, prefix: str
) -> None:
    service = _FakeService(errors={method: RuntimeError("boom")})
    outcome = await _call(name, payload, {"orchestrations": service})
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert prefix in outcome.content
    assert "RuntimeError: boom" in outcome.content
    assert len(service.calls) == 1


@pytest.mark.parametrize(("name", "payload", "method", "_prefix"), _handler_cases())
async def test_service_non_dict_result_collapses_to_tool_failed(
    name: str, payload: dict[str, Any], method: str, _prefix: str
) -> None:
    service = _FakeService(responses={method: "not-a-dict"})
    outcome = await _call(name, payload, {"orchestrations": service})
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert "无法识别的结果" in outcome.content


# —— 批次上报 ——


async def test_report_from_subagent_records_and_warns_out_of_owns() -> None:
    payload = {
        "ok": True,
        "orchestration_id": "orch_1",
        "batch_id": "a",
        "recorded": True,
        "status": "done",
        "changed_files": ["src/a.py", "src/b.py"],
        "out_of_owns": ["src/b.py"],
        "owned": False,
    }
    service = _FakeService({"report": payload})
    definition = _definitions()["orchestration_report"]
    args = definition.args_model.model_validate(
        {
            "batch_id": "a",
            "status": "done",
            "changed_files": ["src/a.py", "src/b.py"],
            "notes": "改完",
            "blocking_issue": "",
        }
    )
    ctx = _ctx({"orchestrations": service, "is_subagent": True}, session_id="child-a-1")
    outcome = await definition.handler(ctx, args)
    assert not outcome.is_error
    assert outcome.value == payload
    assert "有 1 个文件不在本批次 owns 范围内" in outcome.content
    assert "out_of_owns" in outcome.content
    assert "src/b.py" in outcome.content
    assert "越界改动不计入本批次成功" in outcome.content
    method, kwargs = service.calls[0]
    assert method == "report"
    assert kwargs["session_id"] == "child-a-1"
    assert kwargs["batch_id"] == "a"
    assert kwargs["status"] == "done"
    assert kwargs["changed_files"] == ["src/a.py", "src/b.py"]
    assert kwargs["notes"] == "改完"

    owned_service = _FakeService(
        {"report": {**payload, "out_of_owns": [], "owned": True, "changed_files": ["src/a.py"]}}
    )
    owned = await definition.handler(
        _ctx({"orchestrations": owned_service}, session_id="child-a-1"), args
    )
    assert not owned.is_error
    assert "均在 owns 范围内" in owned.content
    assert "改动 1 个文件" in owned.content


async def test_report_main_session_denied_maps_to_tool_denied() -> None:
    service = _FakeService(
        {
            "report": {
                "ok": False,
                "code": "denied",
                "error": "只有编排批次的子会话可以上报（当前会话没有绑定到任何编排批次）",
            }
        }
    )
    outcome = await _call("orchestration_report", {"batch_id": "a"}, {"orchestrations": service})
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_DENIED)
    assert "只有编排批次的子会话可以上报" in outcome.content
    assert outcome.value == {
        "ok": False,
        "code": str(ErrorCode.TOOL_DENIED),
        "reason": "denied",
    }


async def test_huge_payload_content_is_truncated_but_value_survives() -> None:
    payload = _huge_status_payload()
    service = _FakeService({"status": payload})
    outcome = await _call("orchestration_status", {}, {"orchestrations": service})
    assert not outcome.is_error
    assert len(outcome.content) <= 8_000
    assert "已截断" in outcome.content
    assert isinstance(outcome.value, dict)
    assert isinstance(outcome.value["last_error"], str)
    assert len(outcome.value["last_error"]) == 50_000


def test_subagent_request_owns_defaults_to_empty_and_keeps_explicit_value() -> None:
    plain = SubagentRequest(prompt="p", title="t", parent_session="s", turn=1)
    assert plain.owns == ()
    assert plain.step_id is None
    assert plain.readonly is False
    batch = SubagentRequest(
        prompt="p",
        title="t",
        parent_session="s",
        turn=0,
        step_id="a",
        readonly=False,
        owns=("src/a/**",),
    )
    assert batch.owns == ("src/a/**",)
    assert batch.step_id == "a"
    assert batch.turn == 0
