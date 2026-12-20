"""Context 2.0 工具契约：task_recall / task_note 的服务装配、错误语义与参数校验。"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.definitions.task_memory import (
    TaskNoteArgs,
    TaskRecallArgs,
    build_task_memory_tools,
    build_task_note_tool,
    build_task_recall_tool,
)
from universal_agent.extensions.capabilities.tools.definitions.todo import build_todo_tool
from universal_agent.security.policy.permission import DangerLevel


def _ctx(**services: object) -> ToolContext:
    return ToolContext(session_id="s", turn=2, step=3, services=services)


def test_tool_definitions_metadata() -> None:
    recall = build_task_recall_tool()
    note = build_task_note_tool()
    assert recall.name == "task_recall" and note.name == "task_note"
    assert [tool.name for tool in build_task_memory_tools()] == ["task_recall", "task_note"]
    # 回查只读、可并发；笔记会写会话日志，不能声明为并发安全。
    assert recall.danger is DangerLevel.READ and recall.concurrency_safe is True
    assert note.danger is DangerLevel.READ and note.concurrency_safe is False
    assert "只读" in recall.description and "历史版本会标注" in recall.description
    assert "不能改写用户原文" in note.description


async def _noop_handler(ctx: ToolContext, args: object) -> ToolOutcome:
    return ToolOutcome(content="")


def test_derived_schema_drops_presentation_only_keys() -> None:
    """Pydantic 推导的 schema 去掉 title/$defs，但保留约束。"""
    parameters = build_todo_tool().schema().parameters
    assert "title" not in json.dumps(parameters, ensure_ascii=False)
    assert "$defs" not in parameters
    todos = parameters["properties"]["todos"]
    assert todos["maxItems"] == 20
    assert todos["items"]["properties"]["status"]["enum"] == [
        "pending",
        "in_progress",
        "completed",
    ]


def test_external_parameters_are_passed_through_untouched() -> None:
    """MCP/Connector 自带 schema 是服务端契约，不做任何裁剪。"""
    external = {
        "type": "object",
        "title": "External",
        "properties": {"x": {"type": "string", "title": "X"}},
        "$defs": {"d": {"type": "string"}},
    }
    tool = ToolDefinition(
        name="ext",
        description="",
        args_model=TaskRecallArgs,
        handler=_noop_handler,
        parameters=external,
    )
    assert tool.schema().parameters == external


def test_args_validation_bounds() -> None:
    assert TaskRecallArgs().limit == 5 and TaskRecallArgs().offset == 0
    with pytest.raises(ValidationError):
        TaskRecallArgs(limit=0)
    with pytest.raises(ValidationError):
        TaskRecallArgs(limit=21)
    with pytest.raises(ValidationError):
        TaskRecallArgs(offset=-1)
    with pytest.raises(ValidationError):
        TaskNoteArgs(action="delete")  # type: ignore[arg-type]


async def test_missing_services_block_explicitly() -> None:
    recall = build_task_recall_tool()
    note = build_task_note_tool()
    blocked_recall = await recall.handler(_ctx(), TaskRecallArgs(query="x"))
    assert blocked_recall.is_error is True
    assert blocked_recall.code == ErrorCode.TOOL_BLOCKED
    assert "不可用" in blocked_recall.content
    blocked_note = await note.handler(_ctx(), TaskNoteArgs(action="put", text="x"))
    assert blocked_note.is_error is True and blocked_note.code == ErrorCode.TOOL_BLOCKED
    assert "不可用" in blocked_note.content


async def test_recall_wires_service_sync_and_async_and_maps_errors() -> None:
    recall = build_task_recall_tool()
    seen: dict[str, object] = {}

    def sync_recall(**kwargs: object) -> dict[str, object]:
        seen.update(kwargs)
        return {"content": "回查结果正文", "is_error": False, "value": {"total": 1}}

    result = await recall.handler(
        _ctx(task_recall=sync_recall), TaskRecallArgs(query="退款", limit=3)
    )
    assert result.content == "回查结果正文" and result.is_error is False
    assert result.value == {"total": 1}
    assert seen == {
        "query": "退款",
        "record_id": None,
        "kinds": None,
        "include_history": False,
        "limit": 3,
        "offset": 0,
        "task": None,
    }

    async def async_recall(**kwargs: object) -> dict[str, object]:
        return {"content": "异步回查", "is_error": False}

    result2 = await recall.handler(_ctx(task_recall=async_recall), TaskRecallArgs(record_id="R1"))
    assert result2.content == "异步回查"

    def bad_args(**kwargs: object) -> dict[str, object]:
        raise ValueError("bad query")

    err = await recall.handler(_ctx(task_recall=bad_args), TaskRecallArgs(query="?"))
    assert err.is_error is True and err.code == ErrorCode.TOOL_INVALID_ARGUMENTS
    assert "任务回查参数不合法" in err.content

    def boom(**kwargs: object) -> dict[str, object]:
        raise RuntimeError("db down")

    failed = await recall.handler(_ctx(task_recall=boom), TaskRecallArgs(query="?"))
    assert failed.is_error is True and failed.code == ErrorCode.TOOL_FAILED
    assert "任务回查失败" in failed.content

    def not_mapping(**kwargs: object) -> object:
        return ["not", "a", "mapping"]

    broken = await recall.handler(_ctx(task_recall=not_mapping), TaskRecallArgs(query="?"))
    assert broken.is_error is True and broken.code == ErrorCode.TOOL_FAILED
    assert "无法识别" in broken.content


async def test_note_wires_service_and_reports_actions() -> None:
    note = build_task_note_tool()
    calls: list[dict[str, object]] = []

    class _Recorder:
        def __init__(self) -> None:
            self.record = type("Rec", (), {"id": "R7", "status": "active", "text": "记录正文"})()

        def note(self, **kwargs: object) -> object:
            calls.append(kwargs)
            return self.record

    recorder = _Recorder()
    put = await note.handler(
        _ctx(task_memory=recorder),
        TaskNoteArgs(action="put", kind="decision", text="存储改用 SQLite", depends_on=[]),
    )
    assert put.is_error is False and put.value == {
        "record_id": "R7",
        "status": "active",
        "kind": "decision",
    }
    assert "已登记任务记录 R7" in put.content and "记录正文" in put.content
    assert calls[0]["action"] == "put" and calls[0]["turn"] == 2 and calls[0]["step"] == 3

    retired = await note.handler(
        _ctx(task_memory=recorder), TaskNoteArgs(action="retire", record_id="R4")
    )
    assert "已撤销记录 R7" in retired.content
    shared = await note.handler(
        _ctx(task_memory=recorder), TaskNoteArgs(action="share", record_id="R4")
    )
    assert "已把记录 R7 标记为可共享事实" in shared.content

    class _Rejecting:
        def note(self, **kwargs: object) -> ToolOutcome:
            raise ValueError("模型笔记不能替代权威记录 R1")

    rejected = await note.handler(
        _ctx(task_memory=_Rejecting()),
        TaskNoteArgs(action="supersede", text="x", supersedes=["R1"]),
    )
    assert rejected.is_error is True and rejected.code == ErrorCode.TOOL_INVALID_ARGUMENTS
    assert "任务笔记未写入" in rejected.content and "权威记录 R1" in rejected.content
