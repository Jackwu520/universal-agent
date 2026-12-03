"""Universal Agent — 可组合、可持久化的通用智能体运行时。

内部分层（依赖方向严格单向，见 ARCHITECTURE.md §3.5）：

    product → runtime → tools / policy / execution / session / llm / memory → kernel

本文件只暴露版本号。公开 API 在 Phase 1 之后逐步从 ``universal_agent.runtime`` 导出，
在此之前不要 import 未实现的子模块——那只会制造假的完成度。
"""

from __future__ import annotations

__version__ = "0.1.0.dev0"
__all__ = ["__version__"]
