"""执行环境层：文件、进程、未来的浏览器与远端沙箱都从这里出去。"""

from universal_agent.core.execution.base import ExecResult, FileSystem, ShellRunner
from universal_agent.core.execution.handles import ExecHandle, ExecRegistry, OutputSlice
from universal_agent.core.execution.local import ExecError, LocalExecution, Workspace

__all__ = [
    "ExecError",
    "ExecHandle",
    "ExecRegistry",
    "ExecResult",
    "FileSystem",
    "LocalExecution",
    "OutputSlice",
    "ShellRunner",
    "Workspace",
]
