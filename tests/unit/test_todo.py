"""`todo_write` 的契约测试。

测的不是"模型会不会用"，而是三件会悄悄坏掉的事：

1. 计划必须落成**独立事件**——否则刷新页面就看不见，而日志里又查不出原因；
2. 只读档位下必须能用——做只读分析同样要列计划，被拦会让只读模式变得不可用；
3. 投影取**最后一条**——取第一条或合并都会让"已完成"的项在下一轮复活。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fakes.fake_llm import text_stream, tool_stream
from fakes.loop_harness import Harness, types_of
from universal_agent.agent.context.session.events import (
    SessionEvent,
    SessionEventType,
    TodoUpdateData,
    TurnEndReason,
)
from universal_agent.agent.context.session.projection import latest_todos
from universal_agent.agent.intelligence.contracts.types import ToolCallBlock
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.kernel.types.todo import TodoItem, TodoStatus
from universal_agent.platform.infrastructure.observability.summary import tool_summary
from universal_agent.security.policy.permission import PermissionMode

START = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

PLAN = [
    {"content": "读现有实现", "status": "completed"},
    {"content": "写 todo 工具", "status": "in_progress"},
    {"content": "接入事件流", "status": "pending"},
]


async def test_todo_write_lands_as_its_own_event(tmp_path: Path) -> None:
    script = [
        tool_stream([("c1", "todo_write", {"todos": PLAN})]),
        text_stream("规划好了"),
    ]
    harness = Harness(tmp_path, script, mode=PermissionMode.ALLOW)
    agent, fake, log = await harness.build()
    agent.send("拆一下步骤")
    result = await agent.run_turn()

    assert result is not None and result.reason is TurnEndReason.COMPLETED
    assert types_of(log) == [
        SessionEventType.USER_MESSAGE,
        SessionEventType.TURN_START,
        SessionEventType.STEP_START,
        SessionEventType.ASSISTANT_MESSAGE,
        SessionEventType.TOOL_CALL,
        SessionEventType.TOOL_START,
        SessionEventType.TOOL_RESULT,
        SessionEventType.TODO_UPDATE,
        SessionEventType.STEP_END,
        SessionEventType.STEP_START,
        SessionEventType.ASSISTANT_MESSAGE,
        SessionEventType.STEP_END,
        SessionEventType.TURN_END,
    ]
    payload = TodoUpdateData.model_validate(
        next(e for e in log.events if e.type is SessionEventType.TODO_UPDATE).data
    )
    assert [item.status for item in payload.todos] == [
        TodoStatus.COMPLETED,
        TodoStatus.IN_PROGRESS,
        TodoStatus.PENDING,
    ]
    # 计划要回喂给模型，否则下一步的它不知道自己做到哪了。
    tool_messages = [m for m in fake.requests[1].messages if m.role == "tool"]
    assert "进行中" in tool_messages[0].text
    assert "当前应推进第 2 项" in tool_messages[0].text


async def test_todo_write_is_usable_in_readonly_mode(tmp_path: Path) -> None:
    """只读模式的语义是"不许改世界"，不是"不许思考"。"""
    script = [
        tool_stream([("c1", "todo_write", {"todos": PLAN})]),
        text_stream("ok"),
    ]
    harness = Harness(tmp_path, script, mode=PermissionMode.READONLY)
    agent, _, log = await harness.build()
    agent.send("只读分析也要计划")
    await agent.run_turn()

    results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
    assert results and results[0].tool_result_code() is None
    assert any(e.type is SessionEventType.TODO_UPDATE for e in log.events)
    assert not any(e.type is SessionEventType.APPROVAL_ASKED for e in log.events)


async def test_failed_todo_write_does_not_overwrite_plan(tmp_path: Path) -> None:
    """超出 20 项会被参数校验拒掉。此时不能写事件——否则计划被清空成"无"。"""
    oversized = [{"content": f"步骤 {i}", "status": "pending"} for i in range(21)]
    script = [
        tool_stream([("c1", "todo_write", {"todos": oversized})]),
        text_stream("参数错了"),
    ]
    harness = Harness(tmp_path, script, mode=PermissionMode.ALLOW)
    agent, _, log = await harness.build()
    agent.send("列 21 项")
    await agent.run_turn()

    results = [e for e in log.events if e.type is SessionEventType.TOOL_RESULT]
    assert results[0].tool_result_code() == ErrorCode.TOOL_INVALID_ARGUMENTS
    assert not any(e.type is SessionEventType.TODO_UPDATE for e in log.events)


def test_projection_returns_last_snapshot() -> None:
    def event(seq: int, todos: list[dict[str, str]]) -> SessionEvent:
        return SessionEvent(
            seq=seq,
            ts=START,
            type=SessionEventType.TODO_UPDATE,
            data={"todos": todos, "turn": 1, "step": 1},
        )

    events = [
        event(0, [{"content": "a", "status": "pending"}]),
        event(1, [{"content": "a", "status": "completed"}, {"content": "b", "status": "pending"}]),
    ]
    assert [item["content"] for item in latest_todos(events)] == ["a", "b"]
    assert latest_todos(events)[0]["status"] == "completed"
    assert latest_todos([]) == []


def test_summary_reports_progress() -> None:
    value = {"todos": PLAN}
    assert tool_summary("todo_write", {}, value).endswith("（1/3 项完成）")
    assert tool_summary("todo_write", {}, {"todos": []}) == "清空计划"


def test_todo_item_rejects_empty_content() -> None:
    try:
        TodoItem(content="")
    except ValueError:
        return
    raise AssertionError("空任务必须被拒：它会渲染成一行空白，模型之后无法引用它")


def test_todo_write_tool_alone_returns_value() -> None:
    """不跑 loop 也能单独用：value 是 UI 与事件的唯一数据来源。"""
    import asyncio

    from universal_agent.extensions.capabilities.contracts.types import ToolContext
    from universal_agent.extensions.capabilities.tools.definitions.todo import build_todo_tool

    tool = build_todo_tool()
    call = ToolCallBlock(id="c1", name="todo_write", arguments={"todos": PLAN})
    args = tool.args_model.model_validate(call.arguments)
    outcome = asyncio.run(
        tool.handler(ToolContext(session_id=str(new_session_id()), turn=1, step=1), args)
    )
    assert outcome.is_error is False
    assert isinstance(outcome.value, dict)
    assert len(outcome.value["todos"]) == 3
