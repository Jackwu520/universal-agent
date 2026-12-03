"""执行环境层：文件、进程、未来的浏览器与远端沙箱都从这里出去。"""

from universal_agent.execution.base import ExecResult, FileSystem, ShellRunner
from universal_agent.execution.local import ExecError, LocalExecution, Workspace

__all__ = ["ExecError", "ExecResult", "FileSystem", "LocalExecution", "ShellRunner", "Workspace"]
