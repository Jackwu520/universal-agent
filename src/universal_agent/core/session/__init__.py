"""Session 事实层。

依赖：`session → llm.types`（消息契约）+ `kernel`。**不得** import `runtime` / `tools` / `policy`。
"""

from __future__ import annotations

__all__ = ["events", "log", "projection", "repair", "store", "surface"]
