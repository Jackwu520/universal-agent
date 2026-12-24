"""团队语义工具（agent_tree / agent_stop / agent_send / agent_compact）单元测试。

口径（2026-12-24 已拍板，诚实 MVP）：
- `agent_tree` 只聚合当前会话后代（子会话 + 后台 run），不列无关会话；depth/max_nodes 截断。
- `agent_stop` 仅父可停自己的后台子代理；终态不调 cancel；阻塞型子代理明确报不可单独停止。
- `agent_send` 仅注入运行中的子代理（`Agent.steer`），已结束明确报不可用（请重新派发）。
- `agent_compact` 无安全通路时如实返回 `compacted=False`，不假装成功。
- 子代理（`is_subagent=True`）禁用全部 `agent_*`。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from universal_agent.kernel.cancel import CancelCause
from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel
from universal_agent.session.store import SessionMeta
from universal_agent.subagent.runs import SubagentRunRecord, SubagentRunState
from universal_agent.subagent.team_tools import build_agent_team_tools
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

SESSION = "s_root"
T0 = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
TEAM_TOOLS = ("agent_tree", "agent_stop", "agent_send", "agent_compact")


def _meta(
    sid: str,
    *,
    parent: str | None = None,
    created: datetime | None = None,
    title: str | None = None,
    readonly: bool = False,
    cwd: str | None = "C:/ws",
) -> SessionMeta:
    return SessionMeta(
        session_id=sid,
        title=title or sid,
        created=created or T0,
        cwd=cwd,
        parent_session=parent,
        readonly=readonly,
    )


def _record(
    run_id: str,
    *,
    parent: str = SESSION,
    child: str = "",
    state: SubagentRunState = SubagentRunState.RUNNING,
    title: str = "后台任务",
    steps: int = 0,
    result: str | None = None,
    error: str | None = None,
    reason: str | None = None,
) -> SubagentRunRecord:
    return SubagentRunRecord(
        run_id=run_id,
        parent_session=parent,
        child_session=child,
        title=title,
        state=state,
        steps=steps,
        result=result,
        error=error,
        reason=reason,
    )


class FakeStore:
    """只实现团队工具需要的 list_meta。"""

    def __init__(self, metas: list[SessionMeta]) -> None:
        self.metas = list(metas)

    async def list_meta(self) -> list[SessionMeta]:
        return list(self.metas)


class FakeRuns:
    """后台运行登记处的最小替身：记录 cancel 调用，不改写运行态（与真实登记处一致）。"""

    def __init__(self, records: list[SubagentRunRecord] | None = None) -> None:
        self.records: dict[str, SubagentRunRecord] = {r.run_id: r for r in (records or [])}
        self.cancel_calls: list[tuple[str, CancelCause, str | None]] = []

    def get(self, run_id: str) -> SubagentRunRecord | None:
        return self.records.get(run_id)

    def list_runs(self, *, parent_session: str | None = None) -> list[SubagentRunRecord]:
        items = list(self.records.values())
        if parent_session is not None:
            items = [item for item in items if item.parent_session == parent_session]
        return items

    def cancel(
        self, run_id: str, cause: CancelCause = CancelCause.USER, reason: str | None = None
    ) -> bool:
        self.cancel_calls.append((run_id, cause, reason))
        record = self.records.get(run_id)
        if record is None or record.state.terminal:
            return False
        return True


def _ctx(session_id: str = SESSION, **services: Any) -> ToolContext:
    return ToolContext(session_id=session_id, turn=1, step=1, services=services)


def _defs() -> dict[str, ToolDefinition]:
    return {definition.name: definition for definition in build_agent_team_tools()}


async def _call(name: str, ctx: ToolContext, payload: dict[str, Any] | None = None) -> ToolOutcome:
    definition = _defs()[name]
    args = definition.args_model.model_validate(payload or {})
    outcome: ToolOutcome = await definition.handler(ctx, args)
    return outcome


# —— 1. 工具注册与元数据 ——


def test_team_tools_registry_metadata() -> None:
    definitions = build_agent_team_tools()
    by_name = {d.name: d for d in definitions}
    assert set(by_name) == set(TEAM_TOOLS)
    assert "session_send" not in by_name
    for definition in definitions:
        assert definition.category == "delegation"
        assert definition.always_visible is False
        assert definition.parallel_when is None
    assert by_name["agent_tree"].danger is DangerLevel.READ
    assert by_name["agent_tree"].concurrency_safe is True
    assert by_name["agent_stop"].danger is DangerLevel.WRITE
    assert by_name["agent_send"].danger is DangerLevel.EXEC
    assert by_name["agent_compact"].danger is DangerLevel.WRITE
    for name in ("agent_stop", "agent_send", "agent_compact"):
        assert by_name[name].concurrency_safe is False


def test_stop_and_send_and_compact_require_a_target() -> None:
    for name in ("agent_stop", "agent_send", "agent_compact"):
        definition = _defs()[name]
        with pytest.raises(ValidationError):
            definition.args_model.model_validate({})
    with pytest.raises(ValidationError):
        _defs()["agent_stop"].args_model.model_validate({"run_id": "   "})
    with pytest.raises(ValidationError):
        _defs()["agent_tree"].args_model.model_validate({"depth": 0})
    with pytest.raises(ValidationError):
        _defs()["agent_tree"].args_model.model_validate({"max_nodes": 201})


# —— 2. agent_tree ——


def _tree_store() -> FakeStore:
    return FakeStore(
        [
            _meta(SESSION),
            _meta("s_child", parent=SESSION, created=T0 + timedelta(seconds=1)),
            _meta("s_grand", parent="s_child", created=T0 + timedelta(seconds=2)),
            _meta("s_unrelated"),
            _meta("s_unrelated_child", parent="s_unrelated"),
        ]
    )


async def test_tree_aggregates_only_current_session_descendants() -> None:
    runs = FakeRuns(
        [
            _record("run_done", child="s_child", state=SubagentRunState.COMPLETED, steps=3),
            _record("run_live", child="", state=SubagentRunState.RUNNING),
            _record("run_other", parent="s_unrelated", state=SubagentRunState.RUNNING),
        ]
    )
    ctx = _ctx(session_store=_tree_store(), subagent_runs=runs)

    outcome = await _call("agent_tree", ctx)

    assert not outcome.is_error, outcome.content
    value = outcome.value
    assert isinstance(value, dict)
    assert value["root"] == SESSION
    assert value["truncated"] is False
    node_ids = [node["session_id"] for node in value["nodes"]]
    assert node_ids == [SESSION, "s_child", "s_grand"]
    assert "s_unrelated" not in node_ids
    assert "s_unrelated_child" not in node_ids
    root_node = value["nodes"][0]
    assert {run["run_id"] for run in root_node["runs"]} == {"run_done", "run_live"}
    child_node = value["nodes"][1]
    # 运行中的 run 只知道父会话（child_session 为空），因此只挂在父节点下；
    # 终态 run 同时按 child_session 关联到子会话节点。
    assert {run["run_id"] for run in child_node["runs"]} == {"run_done"}
    top_runs = {run["run_id"] for run in value["runs"]}
    assert top_runs == {"run_done", "run_live"}
    assert "s_child" in outcome.content
    assert "s_unrelated" not in outcome.content


async def test_tree_depth_limit_sets_truncated() -> None:
    ctx = _ctx(session_store=_tree_store())
    outcome = await _call("agent_tree", ctx, {"depth": 1})
    value = outcome.value
    assert isinstance(value, dict)
    assert [node["session_id"] for node in value["nodes"]] == [SESSION, "s_child"]
    assert value["truncated"] is True


async def test_tree_max_nodes_limit_sets_truncated() -> None:
    ctx = _ctx(session_store=_tree_store())
    outcome = await _call("agent_tree", ctx, {"max_nodes": 1})
    value = outcome.value
    assert isinstance(value, dict)
    assert [node["session_id"] for node in value["nodes"]] == [SESSION]
    assert value["truncated"] is True


async def test_tree_without_session_store_is_blocked() -> None:
    outcome = await _call("agent_tree", _ctx())
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_BLOCKED)


async def test_tree_clips_run_result_and_error() -> None:
    runs = FakeRuns(
        [
            _record(
                "run_long",
                child="s_child",
                result="r" * 900,
                error="e" * 600,
                state=SubagentRunState.FAILED,
            )
        ]
    )
    ctx = _ctx(session_store=_tree_store(), subagent_runs=runs)
    outcome = await _call("agent_tree", ctx)
    value = outcome.value
    assert isinstance(value, dict)
    run = value["runs"][0]
    assert len(run["result"]) <= 500
    assert len(run["error"]) <= 300
    assert run["state"] == "failed"


# —— 3. agent_stop ——


async def test_stop_by_run_id_cancels_own_background_run() -> None:
    runs = FakeRuns([_record("run_1")])
    ctx = _ctx(session_store=FakeStore([_meta(SESSION)]), subagent_runs=runs)

    outcome = await _call("agent_stop", ctx, {"run_id": "run_1", "reason": "不需要继续了"})

    assert not outcome.is_error, outcome.content
    assert runs.cancel_calls == [("run_1", CancelCause.USER, "不需要继续了")]
    value = outcome.value
    assert isinstance(value, dict)
    assert value["changed"] is True
    assert value["run_id"] == "run_1"
    assert "已请求停止" in outcome.content


async def test_stop_terminal_run_does_not_cancel() -> None:
    runs = FakeRuns([_record("run_done", state=SubagentRunState.COMPLETED)])
    ctx = _ctx(session_store=FakeStore([_meta(SESSION)]), subagent_runs=runs)

    outcome = await _call("agent_stop", ctx, {"run_id": "run_done"})

    assert not outcome.is_error, outcome.content
    assert runs.cancel_calls == []
    value = outcome.value
    assert isinstance(value, dict)
    assert value["changed"] is False
    assert value["state"] == "completed"
    assert "无需停止" in outcome.content


async def test_stop_other_parents_run_is_denied() -> None:
    runs = FakeRuns([_record("run_other", parent="s_other")])
    ctx = _ctx(subagent_runs=runs)

    outcome = await _call("agent_stop", ctx, {"run_id": "run_other"})

    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_DENIED)
    assert "只能停止本会话派出的子代理" in outcome.content
    assert runs.cancel_calls == []


async def test_stop_unknown_run_is_not_found() -> None:
    runs = FakeRuns()
    outcome = await _call("agent_stop", _ctx(subagent_runs=runs), {"run_id": "missing"})
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_NOT_FOUND)


async def test_stop_by_child_session_prefers_running_record() -> None:
    runs = FakeRuns(
        [
            _record("run_old", child="s_child", state=SubagentRunState.COMPLETED),
            _record("run_new", child="s_child", state=SubagentRunState.RUNNING),
        ]
    )
    ctx = _ctx(subagent_runs=runs)

    outcome = await _call("agent_stop", ctx, {"child_session": "s_child"})

    assert not outcome.is_error, outcome.content
    assert runs.cancel_calls == [("run_new", CancelCause.USER, "stopped by parent agent")]
    value = outcome.value
    assert isinstance(value, dict)
    assert value["run_id"] == "run_new"


async def test_stop_blocking_subagent_without_run_explains() -> None:
    store = FakeStore([_meta(SESSION), _meta("s_child", parent=SESSION)])
    runs = FakeRuns()
    ctx = _ctx(session_store=store, subagent_runs=runs)

    outcome = await _call("agent_stop", ctx, {"child_session": "s_child"})

    assert outcome.is_error
    assert "阻塞型子代理" in outcome.content
    assert runs.cancel_calls == []


async def test_stop_unknown_child_session_is_not_found() -> None:
    ctx = _ctx(session_store=FakeStore([_meta(SESSION)]), subagent_runs=FakeRuns())
    outcome = await _call("agent_stop", ctx, {"child_session": "s_ghost"})
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_NOT_FOUND)


# —— 4. agent_send ——


class FakeSteer:
    def __init__(self, response: dict[str, Any]) -> None:
        self.response = response
        self.calls: list[tuple[str, str, str]] = []

    async def __call__(
        self, target_session: str, message: str, *, requester_session: str
    ) -> dict[str, Any]:
        self.calls.append((target_session, message, requester_session))
        return dict(self.response)


async def test_send_delivers_to_running_subagent() -> None:
    steer = FakeSteer({"ok": True, "delivered": True, "error": None, "session_id": "s_child"})
    ctx = _ctx(subagent_steer=steer)

    outcome = await _call(
        "agent_send", ctx, {"child_session": "s_child", "message": "补充：先看 README"}
    )

    assert not outcome.is_error, outcome.content
    assert steer.calls == [("s_child", "补充：先看 README", SESSION)]
    value = outcome.value
    assert isinstance(value, dict)
    assert value["delivered"] is True
    assert value["child_session"] == "s_child"


async def test_send_not_running_asks_to_redelegate() -> None:
    steer = FakeSteer({"ok": False, "delivered": False, "error": "not_running"})
    ctx = _ctx(subagent_steer=steer)

    outcome = await _call("agent_send", ctx, {"child_session": "s_child", "message": "继续"})

    assert outcome.is_error
    assert "重新派发" in outcome.content
    assert "不在运行中" in outcome.content


async def test_send_without_steer_service_is_blocked() -> None:
    outcome = await _call("agent_send", _ctx(), {"child_session": "s_child", "message": "hi"})
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_BLOCKED)


async def test_send_by_run_id_resolves_child_session() -> None:
    runs = FakeRuns([_record("run_done", child="s_child", state=SubagentRunState.COMPLETED)])
    steer = FakeSteer({"ok": True, "delivered": True, "error": None, "session_id": "s_child"})
    ctx = _ctx(subagent_runs=runs, subagent_steer=steer)

    outcome = await _call("agent_send", ctx, {"run_id": "run_done", "message": "收尾"})

    assert not outcome.is_error, outcome.content
    assert steer.calls == [("s_child", "收尾", SESSION)]


async def test_send_by_run_id_not_owner_is_denied() -> None:
    runs = FakeRuns([_record("run_other", parent="s_other", child="s_child")])
    steer = FakeSteer({"ok": True, "delivered": True, "error": None, "session_id": "s_child"})
    ctx = _ctx(subagent_runs=runs, subagent_steer=steer)

    outcome = await _call("agent_send", ctx, {"run_id": "run_other", "message": "hi"})

    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_DENIED)
    assert steer.calls == []


async def test_send_by_run_id_without_child_session_explained() -> None:
    runs = FakeRuns([_record("run_live", child="", state=SubagentRunState.RUNNING)])
    steer = FakeSteer({"ok": True, "delivered": True, "error": None, "session_id": "x"})
    ctx = _ctx(subagent_runs=runs, subagent_steer=steer)

    outcome = await _call("agent_send", ctx, {"run_id": "run_live", "message": "hi"})

    assert outcome.is_error
    assert "child_session" in outcome.content
    assert steer.calls == []


# —— 5. agent_compact ——


async def test_compact_without_service_is_honest_unavailable() -> None:
    ctx = _ctx(subagent_runs=FakeRuns([_record("run_1", child="s_child")]))

    outcome = await _call("agent_compact", ctx, {"child_session": "s_child"})

    assert not outcome.is_error
    assert outcome.value == {"compacted": False, "reason": "unavailable"}
    assert "自动压缩" in outcome.content
    assert "step 边界" in outcome.content


class FakeCompact:
    def __init__(self, response: dict[str, Any]) -> None:
        self.response = response
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, target_session: str, *, requester_session: str) -> dict[str, Any]:
        self.calls.append((target_session, requester_session))
        return dict(self.response)


async def test_compact_service_unavailable_returns_honest_result() -> None:
    compact = FakeCompact({"ok": False, "compacted": False, "error": "unavailable"})
    ctx = _ctx(subagent_compact=compact)

    outcome = await _call("agent_compact", ctx, {"child_session": "s_child"})

    assert not outcome.is_error
    assert outcome.value == {"compacted": False, "reason": "unavailable"}
    assert compact.calls == [("s_child", SESSION)]


async def test_compact_unknown_run_and_other_parent() -> None:
    runs = FakeRuns([_record("run_other", parent="s_other", child="s_child")])
    ctx = _ctx(subagent_runs=runs, subagent_compact=FakeCompact({"ok": True, "compacted": True}))

    missing = await _call("agent_compact", ctx, {"run_id": "missing"})
    assert missing.is_error
    assert missing.code == str(ErrorCode.TOOL_NOT_FOUND)

    denied = await _call("agent_compact", ctx, {"run_id": "run_other"})
    assert denied.is_error
    assert denied.code == str(ErrorCode.TOOL_DENIED)


# —— 6. 子代理禁用 ——


@pytest.mark.parametrize("name", TEAM_TOOLS)
async def test_all_team_tools_blocked_for_subagent(name: str) -> None:
    payloads: dict[str, dict[str, Any]] = {
        "agent_tree": {},
        "agent_stop": {"run_id": "run_1"},
        "agent_send": {"child_session": "s_child", "message": "hi"},
        "agent_compact": {"child_session": "s_child"},
    }
    runs = FakeRuns([_record("run_1", child="s_child")])
    ctx = _ctx(
        is_subagent=True,
        session_store=_tree_store(),
        subagent_runs=runs,
        subagent_steer=FakeSteer({"ok": True, "delivered": True}),
        subagent_compact=FakeCompact({"ok": True, "compacted": True}),
    )

    outcome = await _call(name, ctx, payloads[name])

    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_BLOCKED)
    assert "子代理" in outcome.content
    assert runs.cancel_calls == []
