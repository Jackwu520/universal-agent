"""标识符类型。

`SessionId` 是 `str` 的 `NewType`：运行时零开销，但静态检查能拦住把裸字符串
误当会话标识传递的静默 bug（见 `DECISIONS.md` D-004）。
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Annotated, NewType

from pydantic import Field

SessionId = NewType("SessionId", str)

# 外部 CLI 智能体模型 ID 的统一格式约束；群聊成员契约与 API 请求共用。
ExternalModelName = Annotated[
    str, Field(max_length=96, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,95}$")
]

__all__ = ["ExternalModelName", "SessionId", "new_session_id"]


def new_session_id(now: datetime | None = None) -> SessionId:
    """生成可读且可排序的会话 ID：`s_20261203T044512_a1b2c3`。

    时间前缀让 `runs/` 目录天然按创建顺序排列；随机后缀避免同秒碰撞。
    刻意不用 uuid4：人要在命令行里输入它。
    """
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    return SessionId(f"s_{moment:%Y%m%dT%H%M%S}_{secrets.token_hex(3)}")
