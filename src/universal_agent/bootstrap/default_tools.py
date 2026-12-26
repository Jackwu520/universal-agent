"""内置工具集合。

`build_default_tools` 装配的是**基础**内置工具集合（文件、媒体、删除、shell、目标、
编排、团队/会话等），不是唯一装配点：产品运行时的完整工具表还会在
`bootstrap/application.py` 中按已装配服务追加 connector / skill / 提醒调度 / 语音 /
心跳 / 连接器等领域工具。新增工具按归属选择：不依赖运行时服务的基础工具放这里，
依赖产品服务与配置的放产品装配段。
"""

from pathlib import Path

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
from universal_agent.tool.definitions.ask_user import build_ask_user_tool
from universal_agent.tool.definitions.changes import build_change_tools
from universal_agent.tool.definitions.code_outline import build_code_outline_tools
from universal_agent.tool.definitions.delete import build_delete_tools
from universal_agent.tool.definitions.edit_guard import ReadObservation
from universal_agent.tool.definitions.files import build_file_tools
from universal_agent.tool.definitions.media import (
    DEFAULT_MAX_IMAGE_BYTES,
    DEFAULT_MAX_VIDEO_BYTES,
    DEFAULT_MAX_VIDEO_FRAMES,
    build_media_tools,
)
from universal_agent.tool.definitions.shell import build_shell_tools
from universal_agent.tool.definitions.worktree import build_worktree_tools
from universal_agent.tool.execution.changes import ChangeJournal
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
    changes: ChangeJournal | None = None,
    shell_sandbox: str = "off",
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

    `changes` 是变更台账（写前备份，用于 `revert_change`）：不传时写入仍带 diff 与观察
    守卫，但不留备份；产品层传 `data_dir/changes`，测试可按需注入。

    `shell_sandbox` 透传给 `build_shell_tools(sandbox_mode=...)`：`off`/`subagent`/`always`。
    默认 `off` 保持测试与工具装配的旧行为；产品层（`Runtime`）传 `settings.shell_sandbox`
    （默认 `subagent`）。未知值在工具层按开启沙箱处理（fail-closed）。
    """
    registry = jobs or ExecRegistry()
    image_limit = DEFAULT_MAX_IMAGE_BYTES if max_image_bytes is None else max_image_bytes
    video_limit = DEFAULT_MAX_VIDEO_BYTES if max_video_bytes is None else max_video_bytes
    video_frames = DEFAULT_MAX_VIDEO_FRAMES if max_video_frames is None else max_video_frames
    # 观察守卫的记录由 read_file/write_file/edit_file 与 revert_change 共用同一个实例，
    # 这样回滚后的文件版本状态对守卫仍然成立。
    observation = ReadObservation()
    # todo_write 不碰工作区，但仍从同一入口装配：调用方只需要记住一个函数，
    # 也不用维护"哪些工具需要 execution"的名单。
    return [
        *build_file_tools(execution, observation=observation, changes=changes),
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
        *build_shell_tools(execution, registry, shell_env, sandbox_mode=shell_sandbox),
        *build_goal_tools(),
        # 规划模式与结构化提问（P1-B）：plan_mode/submit_plan 与 ask_user；服务经
        # `ctx.services` 注入（见 runtime_support._turn_deps），子代理由工具自行拒绝。
        *build_plan_mode_tools(),
        # 编排（P1-C2）：orchestration_plan/status/control/report 四件套；服务经
        # `ctx.services["orchestrations"]` 注入（见 runtime_support._turn_deps）。
        *build_orchestration_tools(),
        build_ask_user_tool(),
        build_todo_tool(),
        build_task_tool(),
        build_task_status_tool(),
        # 团队语义（子代理树/停止/注入/压缩）与会话互访（同工作区 session_*）：
        # 在此基础工具集合内一并绑定；权限/边界由各工具静态声明与执行器把守，
        # 产品运行时还会继续追加其余领域工具。
        *build_agent_team_tools(),
        *build_session_tools(),
        # 变更回滚与文件工具同源：共享观察守卫与同一份工作区路径监狱。
        *build_change_tools(execution, changes, observation=observation),
        # 隔离工作区管理（P1-C1）：只声明 worktree_manage，服务经 ctx.services["worktrees"] 注入。
        *build_worktree_tools(),
    ]


__all__ = [
    "build_agent_team_tools",
    "build_ask_user_tool",
    "build_change_tools",
    "build_code_outline_tools",
    "build_default_tools",
    "build_delete_tools",
    "build_file_tools",
    "build_goal_tools",
    "build_media_tools",
    "build_orchestration_tools",
    "build_plan_mode_tools",
    "build_session_tools",
    "build_shell_tools",
    "build_task_status_tool",
    "build_task_tool",
    "build_todo_tool",
    "build_worktree_tools",
]
