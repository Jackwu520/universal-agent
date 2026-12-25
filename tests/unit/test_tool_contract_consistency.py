"""工具参数契约一致性测试。

保证：压缩后的 schema（`ToolDefinition.schema().parameters`）与 Pydantic 校验模型
（`args_model`）在**参数名、必填集合、嵌套结构**上完全一致。这是 TASK-01 的回归网：
`_strip_titles` 曾按键名删 `title`，把 chart 工具的合法参数删掉，导致 schema 与校验
模型不一致（required 有 title、properties 没有）。

判别原则：
- `title` 注解的值是字符串 → 可删（展示噪音）；
- `properties` 里叫 `title` 的参数、或 `$defs` 里叫 `title` 的定义，值是 schema 对象 → 必须保留。
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

import pytest

from universal_agent.memory.cognition import build_cognition_tools
from universal_agent.memory.preferences import build_preference_tools
from universal_agent.memory.store import MemoryStore
from universal_agent.memory.worklog import build_worklog_tools
from universal_agent.notification.tools import build_notify_tools
from universal_agent.scheduler.timers import build_timer_tools
from universal_agent.scheduler.tools import build_schedule_tools
from universal_agent.session.tools import build_session_tools
from universal_agent.subagent.team_tools import build_agent_team_tools
from universal_agent.subagent.tools import (
    build_task_status_tool,
    build_task_tool,
)
from universal_agent.task.tools.goal import build_goal_tools
from universal_agent.task.tools.orchestration import build_orchestration_tools
from universal_agent.task.tools.plan_mode import build_plan_mode_tools
from universal_agent.task.tools.todo import build_todo_tool
from universal_agent.tool.charts import build_visual_tools
from universal_agent.tool.definitions.ask_user import build_ask_user_tool
from universal_agent.tool.definitions.changes import build_change_tools
from universal_agent.tool.definitions.code_outline import build_code_outline_tools
from universal_agent.tool.definitions.delete import build_delete_tools
from universal_agent.tool.definitions.env import build_env_tools
from universal_agent.tool.definitions.files import build_file_tools
from universal_agent.tool.definitions.llm_media import build_llm_media_tools
from universal_agent.tool.definitions.media import build_media_tools
from universal_agent.tool.definitions.shell import build_shell_tools
from universal_agent.tool.definitions.worktree import build_worktree_tools
from universal_agent.tool.execution.changes import ChangeJournal
from universal_agent.tool.execution.handles import ExecRegistry
from universal_agent.tool.execution.local import LocalExecution, Workspace
from universal_agent.tool.types import (
    ToolDefinition,
    _compact_tool_parameters,
    _drop_root_docstring,
)
from universal_agent.voice.tools import build_voice_tools
from universal_agent.world.browser.tools import build_browser_tools
from universal_agent.world.desktop.tools import build_desktop_tools
from universal_agent.world.generation.tools import build_generation_tools


def _all_tool_defs() -> list[ToolDefinition]:
    execution = LocalExecution(Workspace(Path(".")))
    jobs = ExecRegistry()
    return [
        *build_file_tools(execution),
        *build_media_tools(execution),
        *build_delete_tools(execution),
        *build_code_outline_tools(execution),
        *build_change_tools(execution, ChangeJournal(workspace=execution.workspace)),
        *build_shell_tools(execution, jobs),
        *build_goal_tools(),
        *build_plan_mode_tools(),
        *build_orchestration_tools(),
        build_ask_user_tool(),
        build_todo_tool(),
        build_task_tool(),
        build_task_status_tool(),
        *build_agent_team_tools(),
        *build_session_tools(),
        *build_visual_tools(),
        *build_worktree_tools(),
        *build_schedule_tools(),
        *build_timer_tools(),
        *build_notify_tools(),
        *build_preference_tools(
            MemoryStore(Path(tempfile.gettempdir()) / "ua-contract-memory.jsonl")
        ),
        *build_cognition_tools(),
        *build_worklog_tools(),
        *build_voice_tools(),
        *build_llm_media_tools(),
        *build_generation_tools(),
        *build_browser_tools(),
        *build_desktop_tools(),
        *build_env_tools(),
    ]


def _shape(node: Any) -> Any:
    """抽出 schema 的骨架：参数名、required、类型、嵌套结构；忽略描述/title 等注解。"""
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    if "type" in node:
        out["type"] = node["type"]
    if "enum" in node:
        out["enum"] = node["enum"]
    if "default" in node:
        out["default"] = node["default"]
    if "minimum" in node:
        out["minimum"] = node["minimum"]
    if "maximum" in node:
        out["maximum"] = node["maximum"]
    if "properties" in node:
        out["properties"] = {k: _shape(v) for k, v in node["properties"].items()}
    if "required" in node:
        out["required"] = sorted(node["required"])
    if "items" in node:
        out["items"] = _shape(node["items"])
    if "anyOf" in node:
        out["anyOf"] = [_shape(v) for v in node["anyOf"]]
    return out


def _inline_and_shape(schema: dict[str, Any]) -> Any:
    """原始 schema 也走同样的内联/压缩，再比骨架，避免 $defs/$ref 造成假差异。"""
    cleaned = _compact_tool_parameters(_drop_root_docstring(json.loads(json.dumps(schema))))
    return _shape(cleaned)


def test_chart_title_parameter_preserved() -> None:
    """判别性回归：三个图表工具的 title 参数必须在 schema 里且仍必填。"""
    defs = {d.name: d for d in build_visual_tools()}
    for name in ("chart_bar", "chart_line", "diagram_flow"):
        params = defs[name].schema().parameters
        assert "title" in params["properties"], f"{name}: title 参数被误删"
        assert "title" in params["required"], f"{name}: title 必填标记丢失"
        assert params["properties"]["title"]["type"] == "string"


@pytest.mark.parametrize("definition", _all_tool_defs(), ids=lambda d: d.name)
def test_schema_matches_validation_model(definition: ToolDefinition) -> None:
    """压缩后 schema 的骨架必须与 args_model 原始 schema 完全一致（含嵌套）。"""
    if definition.parameters is not None:
        pytest.skip("外部 MCP/Connector 自带 schema，不走 Pydantic 压缩路径")
    raw = definition.args_model.model_json_schema()
    expected = _inline_and_shape(raw)
    actual = _shape(definition.schema().parameters)
    assert actual == expected, (
        f"{definition.name}: schema 与校验模型不一致\n"
        f"expected={json.dumps(expected, ensure_ascii=False, sort_keys=True)}\n"
        f"actual  ={json.dumps(actual, ensure_ascii=False, sort_keys=True)}"
    )


def test_required_subset_of_properties_all_tools() -> None:
    """所有内置工具的 required 必须是 properties 的子集（递归）。"""

    def walk(node: Any, path: str) -> None:
        if not isinstance(node, dict):
            return
        props = node.get("properties", {})
        req = set(node.get("required", []))
        ghost = req - set(props)
        assert not ghost, f"{path}: required 含不存在的参数 {ghost}"
        for key, value in props.items():
            walk(value, f"{path}.{key}")
        if "items" in node:
            walk(node["items"], f"{path}[]")

    for definition in _all_tool_defs():
        if definition.parameters is not None:
            continue
        walk(definition.schema().parameters, definition.name)
