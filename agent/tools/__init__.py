"""工具层：注册表 + 统一执行器 + 受控调用流水线。

公开导出（供包门面与外部消费）：
    ToolRegistry, ToolExecutor, ToolDefinition, ToolResult

子模块划分：
    registry.py  查表 -> 调 handler -> 包结果（执行逻辑唯一一份）
    waterfall.py 洋葱式中间件机制（三段管线的发动机）
    pipeline.py  prepare -> dispatch -> complete 受控管线

注意：包内 import 一律指向具体模块，不指向包根。
"""

from .registry import ToolDefinition, ToolExecutor, ToolRegistry, ToolResult

__all__ = ["ToolDefinition", "ToolExecutor", "ToolRegistry", "ToolResult"]
