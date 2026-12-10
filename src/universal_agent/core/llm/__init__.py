"""LLM 层：模型无关的请求/流契约与 provider 适配器。

依赖方向：`llm` 只依赖 `kernel`。它**不知道** session、tool、agent 的存在。
"""

from __future__ import annotations

__all__ = ["adapter", "fold", "meter", "openai_compat", "registry", "retry", "types"]
