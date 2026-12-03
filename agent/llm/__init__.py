"""模型层：LLM Protocol（能力接缝）、消息类型与 mock 实现。

公开导出（供包门面与外部消费）：
    LLM, LLMResponse, Message, MockLLM, ToolCall, TokenUsage

真实 provider 适配器见 openai_compat 模块（按需导入，不随包加载）。
"""

from .base import LLM, LLMResponse, Message, MockLLM, ToolCall, TokenUsage

__all__ = ["LLM", "LLMResponse", "Message", "MockLLM", "ToolCall", "TokenUsage"]
