"""视图层：每一步"模型看什么"（builder）与"上下文占多少"（meter）。

公开导出（供包门面与外部消费）：
    Context, ContextBuilder                       —— 视图组装
    TokenMeter, TokenMeasurement, TokenBreakdown  —— 压力计量
    CHARS_PER_TOKEN, estimate_message, estimate_tools_tokens

子模块划分：
    builder.py  system 规则 + 运行时提示 + 记忆组装成最终 Context
    meter.py    锚点（真实 usage）+ 增量（启发式）的上下文压力测量

注意：包内 import 一律指向具体模块，不指向包根。
"""

from .builder import Context, ContextBuilder
from .meter import (
    CHARS_PER_TOKEN,
    TokenBreakdown,
    TokenMeasurement,
    TokenMeter,
    estimate_message,
    estimate_tools_tokens,
)

__all__ = [
    "CHARS_PER_TOKEN",
    "Context",
    "ContextBuilder",
    "TokenBreakdown",
    "TokenMeasurement",
    "TokenMeter",
    "estimate_message",
    "estimate_tools_tokens",
]
