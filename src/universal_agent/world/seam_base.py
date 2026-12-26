"""World 能力接缝共享的错误基类。

web / news / music 三个接缝的 `*Error` 形状相同：`Exception(message, *, status: ActionStatus)`，
由 `status` 决定工具回执里的 `ActionStatus`。各接缝保留自己的类名与 docstring。
"""

from __future__ import annotations

from universal_agent.tool.types import ActionStatus


class SeamError(Exception):
    """能力接缝可归因的失败。`status` 直接决定工具回执里的 `ActionStatus`。"""

    def __init__(self, message: str, *, status: ActionStatus) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


__all__ = ["SeamError"]
