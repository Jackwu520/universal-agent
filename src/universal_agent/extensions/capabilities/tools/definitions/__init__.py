"""内置工具集合。

`build_default_tools` 是唯一装配点：新增内置工具只改这里，Agent 与 CLI 都不需要知道。
"""

from universal_agent.extensions.capabilities.contracts.types import ToolDefinition
from universal_agent.extensions.capabilities.tools.definitions.files import build_file_tools
from universal_agent.extensions.capabilities.tools.definitions.goal import build_goal_tools
from universal_agent.extensions.capabilities.tools.definitions.shell import build_shell_tools
from universal_agent.extensions.capabilities.tools.definitions.task import (
    build_task_status_tool,
    build_task_tool,
)
from universal_agent.extensions.capabilities.tools.definitions.todo import build_todo_tool
from universal_agent.platform.infrastructure.execution.handles import ExecRegistry
from universal_agent.platform.infrastructure.execution.local import LocalExecution
from universal_agent.platform.infrastructure.execution.shells import ShellEnvironment


def build_default_tools(
    execution: LocalExecution,
    *,
    jobs: ExecRegistry | None = None,
    shell_env: ShellEnvironment | None = None,
) -> list[ToolDefinition]:
    """装配全部内置工具。

    `shell_env` 是**可选**的：不传就现场探测，于是绝大多数调用点无需知道 shell 探测的存在；
    测试需要固定方言时注入。工具描述据此生成，和 prompt 环境节共用同一份事实。

    `jobs` 是**可选**的：不传就现造一个，于是测试可以只 `build_default_tools(execution)`
    而三件 shell 工具之间仍然共享同一个注册表。产品层传自己的那个，这样它才能在
    `close()` 里把所有后台进程收掉——否则会话结束时后台进程会活过 Runtime。
    """
    registry = jobs or ExecRegistry()
    # todo_write 不碰工作区，但仍从同一入口装配：调用方只需要记住一个函数，
    # 也不用维护"哪些工具需要 execution"的名单。
    return [
        *build_file_tools(execution),
        *build_shell_tools(execution, registry, shell_env),
        *build_goal_tools(),
        build_todo_tool(),
        build_task_tool(),
        build_task_status_tool(),
    ]


__all__ = [
    "build_default_tools",
    "build_file_tools",
    "build_goal_tools",
    "build_shell_tools",
    "build_task_status_tool",
    "build_task_tool",
    "build_todo_tool",
]
