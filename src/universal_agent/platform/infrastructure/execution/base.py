"""执行环境：所有副作用最终都从这一层出去。

Tool 只知道"读文件 / 跑命令"，不知道是本地、容器还是远端。
换执行环境时改的是 `LocalExecution` 的装配，不是 20 个工具实现——这是这一层唯一的理由。
"""

from __future__ import annotations

from typing import Protocol

from universal_agent.agent.intelligence.contracts.types import StrictModel
from universal_agent.agent.kernel.types.cancel import CancelToken


class ExecResult(StrictModel):
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0
    timed_out: bool = False
    duration_ms: int = 0
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


class ShellRunner(Protocol):
    async def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout_s: float | None = None,
        cancel: CancelToken | None = None,
    ) -> ExecResult: ...


class FileSystem(Protocol):
    async def read_text(self, path: str, *, limit: int) -> str: ...

    async def write_text(self, path: str, text: str) -> int: ...

    async def list_dir(self, path: str) -> list[str]: ...
