"""内置工具集合。

`build_default_tools` 是唯一装配点：新增内置工具只改这里，Agent 与 CLI 都不需要知道。
"""

from pathlib import Path

from universal_agent.subagent.tools import (
    build_task_status_tool,
    build_task_tool,
)
from universal_agent.task.tools.goal import build_goal_tools
from universal_agent.task.tools.todo import build_todo_tool
from universal_agent.tool.definitions.code_outline import build_code_outline_tools
from universal_agent.tool.definitions.delete import build_delete_tools
from universal_agent.tool.definitions.files import build_file_tools
from universal_agent.tool.definitions.media import (
    DEFAULT_MAX_IMAGE_BYTES,
    DEFAULT_MAX_VIDEO_BYTES,
    DEFAULT_MAX_VIDEO_FRAMES,
    build_media_tools,
)
from universal_agent.tool.definitions.shell import build_shell_tools
from universal_agent.tool.execution.handles import ExecRegistry
from universal_agent.tool.execution.local import LocalExecution
from universal_agent.tool.execution.shells import ShellEnvironment
from universal_agent.tool.types import ToolDefinition


def build_default_tools(
    execution: LocalExecution,
    *,
    jobs: ExecRegistry | None = None,
    shell_env: ShellEnvironment | None = None,
    max_image_bytes: int | None = None,
    max_video_bytes: int | None = None,
    max_video_frames: int | None = None,
    frames_dir: Path | None = None,
) -> list[ToolDefinition]:
    """装配全部内置工具。

    `shell_env` 是**可选**的：不传就现场探测，于是绝大多数调用点无需知道 shell 探测的存在；
    测试需要固定方言时注入。工具描述据此生成，和 prompt 环境节共用同一份事实。

    `jobs` 是**可选**的：不传就现造一个，于是测试可以只 `build_default_tools(execution)`
    而三件 shell 工具之间仍然共享同一个注册表。产品层传自己的那个，这样它才能在
    `close()` 里把所有后台进程收掉——否则会话结束时后台进程会活过 Runtime。

    `max_image_bytes` / `max_video_bytes` / `max_video_frames` / `frames_dir` 都是
    **可选**的：不传用 `read_image`/`read_video` 的保守默认值（5 MiB / 100 MiB /
    6 帧 / `<workspace>/.ua/media/frames`），产品层从 `UA_MEDIA_*` 与 `data_dir` 传入。
    """
    registry = jobs or ExecRegistry()
    image_limit = DEFAULT_MAX_IMAGE_BYTES if max_image_bytes is None else max_image_bytes
    video_limit = DEFAULT_MAX_VIDEO_BYTES if max_video_bytes is None else max_video_bytes
    video_frames = DEFAULT_MAX_VIDEO_FRAMES if max_video_frames is None else max_video_frames
    # todo_write 不碰工作区，但仍从同一入口装配：调用方只需要记住一个函数，
    # 也不用维护"哪些工具需要 execution"的名单。
    return [
        *build_file_tools(execution),
        *build_media_tools(
            execution,
            max_image_bytes=image_limit,
            max_video_bytes=video_limit,
            max_video_frames=video_frames,
            frames_dir=frames_dir,
        ),
        # 删除与文件工具同一装配点：共用 execution.workspace 这一份路径监狱。
        *build_delete_tools(execution),
        # 源码大纲与文件工具同源：只读定位 + 可选分节注释维护（写动作由 danger_when 细化）。
        *build_code_outline_tools(execution),
        *build_shell_tools(execution, registry, shell_env),
        *build_goal_tools(),
        build_todo_tool(),
        build_task_tool(),
        build_task_status_tool(),
    ]


__all__ = [
    "build_code_outline_tools",
    "build_default_tools",
    "build_delete_tools",
    "build_file_tools",
    "build_goal_tools",
    "build_media_tools",
    "build_shell_tools",
    "build_task_status_tool",
    "build_task_tool",
    "build_todo_tool",
]
