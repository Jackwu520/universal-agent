"""编辑前观察守卫（read-before-edit）。

`edit_file` 与覆盖已有文件的 `write_file` 在落盘前必须满足两条：

1. 本会话成功 `read_file` 过这个文件；
2. 文件内容自那次读取后没有被改过（sha256 一致）。

守卫状态按 `(session_id, 工作区相对路径)` 隔离：不同会话互不继承观察结果——
A 会话读过的文件，B 会话没读过就是没读过。`read_file` 成功读取、写入类工具成功写入
之后由同一个 `ReadObservation` 记录最新指纹，所以「写完接着改」不需要重新读。

不挂在 `tools/pre-execute` 全局总线上：总线看到的是原始参数，看不到"读到的是哪个版本"；
版本事实只由 `read_file` 自己产生——把记录与校验放在同一组闭包里，事实只有一份。
"""

from __future__ import annotations

from universal_agent.kernel.errors import ErrorCode
from universal_agent.tool.types import ToolOutcome


class ReadObservation:
    """按 `(session_id, workspace_root, 工作区相对路径)` 记录最近一次观察到（读取或写入）的文件指纹。

    带上 `workspace_root`：同一会话在两个项目读同名相对路径时，观察记录不能互相串用。
    """

    def __init__(self) -> None:
        self._seen: dict[tuple[str, str, str], str] = {}

    def record(
        self, session_id: str, path: str, sha256: str, *, workspace_root: str = ""
    ) -> None:
        self._seen[(session_id, workspace_root, path)] = sha256

    def get(self, session_id: str, path: str, *, workspace_root: str = "") -> str | None:
        return self._seen.get((session_id, workspace_root, path))

    def forget(self, session_id: str, path: str, *, workspace_root: str = "") -> None:
        self._seen.pop((session_id, workspace_root, path), None)

    def clear(self, session_id: str | None = None) -> None:
        if session_id is None:
            self._seen.clear()
            return
        self._seen = {key: value for key, value in self._seen.items() if key[0] != session_id}


def check_observed(
    observation: ReadObservation,
    *,
    session_id: str,
    path: str,
    current_sha256: str,
    workspace_root: str = "",
) -> ToolOutcome | None:
    """校验 `path` 在本会话、本工作区已观察且读后未变；通过返回 None，否则返回失败结果。"""
    seen = observation.get(session_id, path, workspace_root=workspace_root)
    if seen is None:
        return ToolOutcome(
            content=(
                f"{path} has not been read in this session; "
                "call read_file on it before modifying it"
            ),
            is_error=True,
            code=str(ErrorCode.FS_NOT_OBSERVED),
            value={"path": path},
        )
    if seen != current_sha256:
        return ToolOutcome(
            content=(
                f"{path} changed since it was last read; call read_file again before modifying it"
            ),
            is_error=True,
            code=str(ErrorCode.FS_STALE_VERSION),
            value={"path": path},
        )
    return None


__all__ = ["ReadObservation", "check_observed"]
