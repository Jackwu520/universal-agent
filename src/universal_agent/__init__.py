"""Universal Agent — 可组合、可持久化的通用智能体运行时。

内部分层（依赖方向严格单向，由 `tests/test_layering.py` 强制）：

    kernel ← llm ← session ← runtime ← product
    kernel ← policy ← tools ← extensions
    kernel ← execution ← tools

本文件只暴露版本号。真正的入口是：
- 命令行：`python -m universal_agent`
- 装配：`universal_agent.app.product.runtime.Runtime`
- 运行时：`universal_agent.agent.runtime.agent.Agent`
"""

from __future__ import annotations

__version__ = "0.1.0.dev1"
__all__ = ["__version__"]
