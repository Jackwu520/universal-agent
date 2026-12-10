"""标识符类型。

`TurnNo` / `StepNo` / `Seq` 都是 `int` 的 `NewType`：运行时零开销，但静态检查能拦住
`turn=step` 这类在日志里看起来完全正常的静默 bug（见 `DECISIONS.md` D-004）。
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import NewType

SessionId = NewType("SessionId", str)
ToolCallId = NewType("ToolCallId", str)
TurnNo = NewType("TurnNo", int)
StepNo = NewType("StepNo", int)
Seq = NewType("Seq", int)

__all__ = ["Seq", "SessionId", "StepNo", "ToolCallId", "TurnNo", "new_session_id"]


def new_session_id(now: datetime | None = None) -> SessionId:
    """生成可读且可排序的会话 ID：`s_20261203T044512_a1b2c3`。

    时间前缀让 `runs/` 目录天然按创建顺序排列；随机后缀避免同秒碰撞。
    刻意不用 uuid4：人要在命令行里输入它。
    """
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    return SessionId(f"s_{moment:%Y%m%dT%H%M%S}_{secrets.token_hex(3)}")
