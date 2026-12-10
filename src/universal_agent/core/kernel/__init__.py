"""Kernel：无业务语义的基础设施。

依赖方向：本包**不得** import 项目内任何其他包。它是所有层的汇点，反向依赖一律视为设计错误。
"""

from __future__ import annotations

__all__ = ["cancel", "clock", "container", "errors", "events", "ids"]
