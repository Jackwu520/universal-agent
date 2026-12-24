"""导出渲染与工具摘要。

摘要全部走 `ToolOutcome.value`，不解析 content 文本；这里把每个内置工具的分支钉死，
并覆盖两个退化路径：字段缺失（本字段引入前的老日志）与失败（展示原因而非"做了什么"）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.ids import new_session_id
from universal_agent.model.types import (
    AssistantMessage,
    TextBlock,
    ToolResultMessage,
    Usage,
)
from universal_agent.observability.summary import (
    failure_reason,
    tool_summary,
)
from universal_agent.session.events import (
    SessionEventType,
    TurnEndReason,
)
from universal_agent.session.export import (
    render_json,
    render_markdown,
)
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore


@pytest.fixture
def store(tmp_path: Path) -> JsonlStore:
    return JsonlStore(tmp_path / "runs")


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock()


async def make_log(store: JsonlStore, clock: FrozenClock) -> SessionLog:
    return await SessionLog.create(
        store, clock, session_id=new_session_id(clock.now()), title="导出演示", cwd="/work"
    )


# —— 摘要规则 ——


def test_list_dir_reports_entry_count_not_first_entry() -> None:
    # 回归用例：曾经把 content 首行（".env"）当成摘要，读起来像"写入了 .env"。
    summary = tool_summary("list_dir", {"path": "."}, {"count": 20}, ".env\n.git\n.ua")
    assert summary == "列出 工作区根目录（20 项）"


def test_list_dir_empty_and_missing_value() -> None:
    assert tool_summary("list_dir", {"path": "sub"}, {"count": 0}) == "列出 sub（空目录）"
    # 老日志没有 value：允许退化为不带计数，但不能报错。
    assert tool_summary("list_dir", {"path": "sub"}, None, "a\nb") == "列出 sub"


def test_write_file_shows_bytes() -> None:
    assert tool_summary("write_file", {"path": "a.txt"}, {"bytes": 39}) == "写入 a.txt（39 字节）"


def test_read_file_shows_total_lines() -> None:
    assert tool_summary("read_file", {"path": "x.py"}, {"lines": 120}) == "读取 x.py（共 120 行）"


def test_edit_file_shows_replacements() -> None:
    summary = tool_summary("edit_file", {"path": "x.py"}, {"replacements": 3})
    assert summary == "编辑 x.py（替换 3 处）"


def test_shell_shows_command_and_exit_code() -> None:
    args = {"command": "python x.py"}
    assert tool_summary("shell", args, {"exit_code": 0}) == "执行 python x.py（exit=0）"


def test_todo_and_task_summaries() -> None:
    """这两个工具没有 path/command 参数，走 default 分支会显示成「todo_write todo_write」。"""
    todos = [{"content": "a", "status": "completed"}, {"content": "b", "status": "pending"}]
    assert tool_summary("todo_write", {}, {"todos": todos}) == "更新计划（1/2 项完成）"
    assert tool_summary("todo_write", {}, {"todos": []}) == "清空计划"

    args = {"description": "统计模块数"}
    value = {"session_id": "s_1", "reason": "completed", "steps": 3}
    assert tool_summary("task", args, value) == "子代理「统计模块数」（3 步）"
    failed = {"session_id": "s_1", "reason": "blocked", "steps": 24}
    assert "未完成" in tool_summary("task", args, failed)


def test_shell_clips_long_command() -> None:
    summary = tool_summary("shell", {"command": "x" * 200}, {"exit_code": 0})
    assert "…" in summary
    assert len(summary) < 100


def test_grep_and_glob_show_counts() -> None:
    assert tool_summary("grep", {"pattern": "TODO"}, {"count": 5}) == "搜索 TODO（5 处命中）"
    assert (
        tool_summary("grep", {"pattern": "TODO", "include": "*.py"}, {"count": 5})
        == "搜索 TODO in *.py（5 处命中）"
    )
    assert (
        tool_summary("glob", {"pattern": "**/*.py"}, {"count": 12}) == "匹配 **/*.py（12 个文件）"
    )


def test_delete_path_summary_shows_channel_and_count() -> None:
    single = tool_summary(
        "delete_path",
        {"path": "tmp/a.txt"},
        {"deleted": 1, "total": 1, "permanent": False},
    )
    assert single == "删除（进回收站） tmp/a.txt（成功 1 条）"
    many = tool_summary(
        "delete_path",
        {"paths": ["a.txt", "b.txt", "c.txt"], "permanent": True},
        {"deleted": 2, "total": 3, "permanent": True},
    )
    assert many == "彻底删除 共 3 个条目（成功 2 条）"
    # 老日志没有 value：不给成功计数，措辞仍按参数区分
    assert tool_summary("delete_path", {"path": "x"}, None) == "删除（进回收站） x"


def test_code_outline_summary_read_and_maintain() -> None:
    read = tool_summary(
        "code_outline",
        {"path": "app.py"},
        {"sections_count": 4, "symbols_count": 12},
    )
    assert read == "查看大纲 app.py（分节 4 个，符号 12 个）"
    maintain = tool_summary(
        "code_outline",
        {"path": "app.py", "action": "maintain"},
        {"inserted": 3},
    )
    assert maintain == "维护大纲 app.py（插入 3 处分节注释）"
    # 老日志缺字段：省略括号，不报错
    assert tool_summary("code_outline", {"path": "app.py"}, None) == "查看大纲 app.py"
    assert (
        tool_summary("code_outline", {"path": "app.py", "action": "maintain"}, None)
        == "维护大纲 app.py"
    )


def test_unknown_tool_falls_back_to_first_line() -> None:
    # 摘要不带工具名：调用方左边已经写了名字（`✓ custom_tool <摘要>`）。
    # 带名字会渲染成 "custom_tool custom_tool 第一行内容"。
    summary = tool_summary("custom_tool", {}, None, "\n第一行内容\n第二行")
    assert summary == "第一行内容"
    # 没有内容时退回工具名，调用方据此判断"没有可展示的摘要"。
    assert tool_summary("custom_tool", {}, None, "") == "custom_tool"


def test_failure_reason_skips_blank_lines_and_clips() -> None:
    assert failure_reason("\n  权限被拒绝  \n后续") == "权限被拒绝"
    assert failure_reason("") == "失败（工具未返回原因）"
    assert failure_reason("x" * 500).endswith("…")


# —— markdown 导出 ——


async def test_markdown_renders_tool_lines_with_arguments(
    store: JsonlStore, clock: FrozenClock
) -> None:
    log = await make_log(store, clock)
    log.user_message("列出目录再写个文件")
    log.turn_start(1)
    log.step_start(1, 1)
    log.tool_call("c1", "list_dir", {"path": "."}, turn=1, step=1)
    log.tool_start("c1", turn=1, step=1)
    log.tool_result(
        ToolResultMessage(tool_call_id="c1", content=[TextBlock(text=".env\n.git")]),
        duration_ms=7,
        value={"count": 2},
    )
    log.assistant_message(
        AssistantMessage(content=[TextBlock(text="写好了")]),
        usage=Usage(input_tokens=40, output_tokens=8),
    )
    log.step_end(1, 1)
    log.turn_end(1, TurnEndReason.COMPLETED)

    body = render_markdown(log)

    assert "> ✓ `list_dir` 列出 工作区根目录（2 项） · 7 ms" in body
    assert "## 用户" in body and "## 助手" in body
    assert "写好了" in body
    assert "40 输入 / 8 输出 tokens" in body


async def test_markdown_failed_tool_shows_reason(store: JsonlStore, clock: FrozenClock) -> None:
    log = await make_log(store, clock)
    log.turn_start(1)
    log.step_start(1, 1)
    log.tool_call("c1", "write_file", {"path": "a.txt"}, turn=1, step=1)
    log.tool_start("c1", turn=1, step=1)
    log.tool_result(
        ToolResultMessage(
            tool_call_id="c1", content=[TextBlock(text="denied by policy")], is_error=True
        ),
        code="TOOL_DENIED",
        duration_ms=1,
        value={"bytes": 0},
    )
    log.step_end(1, 1)

    body = render_markdown(log)

    assert "> ✗ `write_file` denied by policy · 1 ms" in body
    # 失败时不能显示"写入了 0 字节"——那会把拒绝说成成功。
    assert "写入" not in body
    assert "1 次失败" in body


async def test_json_export_keeps_value_and_metrics(store: JsonlStore, clock: FrozenClock) -> None:
    log = await make_log(store, clock)
    log.turn_start(1)
    log.step_start(1, 1)
    log.tool_call("c1", "read_file", {"path": "x.py"}, turn=1, step=1)
    log.tool_start("c1", turn=1, step=1)
    log.tool_result(
        ToolResultMessage(tool_call_id="c1", content=[TextBlock(text="1| x")]),
        duration_ms=2,
        value={"lines": 1},
    )
    log.step_end(1, 1)

    payload = json.loads(render_json(log))
    assert payload["metrics"]["tool_calls"] == 1
    result = next(e for e in payload["events"] if e["type"] == SessionEventType.TOOL_RESULT)
    assert result["data"]["value"] == {"lines": 1}
