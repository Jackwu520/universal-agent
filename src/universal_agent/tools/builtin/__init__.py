"""内置工具集合。

`build_default_tools` 是唯一装配点：新增内置工具只改这里，Agent 与 CLI 都不需要知道。
"""

from universal_agent.execution.local import LocalExecution
from universal_agent.tools.builtin.files import build_file_tools
from universal_agent.tools.builtin.shell import build_shell_tool
from universal_agent.tools.types import ToolDefinition


def build_default_tools(execution: LocalExecution) -> list[ToolDefinition]:
    return [*build_file_tools(execution), build_shell_tool(execution)]


__all__ = ["build_default_tools", "build_file_tools", "build_shell_tool"]
