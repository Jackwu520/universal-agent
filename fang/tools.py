"""Tool Runtime：注册表 + 执行器 + 统一结果结构。

对应 DeepSeek Harness：
- ToolDefinition/ToolResult → packages/core/tools/src/contracts.ts
- ToolRegistry             → packages/core/tools/src/registry.ts
- ToolExecutor             → pipeline.ts + batch.ts 的极简版

Harness 的工具执行是一条受控流水线（pre-execute → guard → execute → result）；
我们第一阶段只保留两个关键点：
1. 所有工具调用都经过同一个 execute() 入口（而不是 Agent 直接调函数）
2. 无论成功失败都返回统一的 ToolResult（错误不炸穿循环）
这样以后要加权限、超时、日志，只需要改这一个地方。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from .llm import ToolCall


@dataclass
class ToolResult:
    """工具执行结果。is_error=True 表示失败，但仍是合法结果，要回到模型。"""

    content: str
    is_error: bool = False

@dataclass
class ToolDefinition:
    """一个工具的描述：名字、给模型看的说明、参数 schema、真正执行的函数。"""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., str]


class ToolRegistry:
    """注册表：保存所有工具，并向 LLM 提供它们的可读描述。"""


    def __init__(self)->None:
        self._tools:dict[str,ToolDefinition]={}

    def register(self, tool: ToolDefinition) -> None:
        if tool.name in self._tools:
            raise ValueError(f"工具已注册: {tool.name}")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[ToolDefinition]:
        return self._tools.get(name)

    def specs(self) -> list[dict[str, Any]]:
        """给 LLM 的工具清单：只含描述，不含 Python 函数。"""
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            }
            for tool in self._tools.values()
        ]

class ToolExecutor:
    """统一执行入口：把 ToolCall 变成 ToolResult。

    这里是未来加权限/审批/超时/日志的唯一位置。
    当前实现故意简单：查工具 → 调函数 → 包结果；异常转成 is_error 结果。
    """
    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry

    def execute(self, call: ToolCall) -> ToolResult:
        tool = self.registry.get(call.name)
        if tool is None:
            return ToolResult(content=f"未知工具: {call.name}", is_error=True)
        try:
            content = tool.handler(**call.arguments)
            return ToolResult(content=str(content))
        except Exception as exc:  # 错误也是一种结果，必须回到模型
            return ToolResult(content=f"工具执行失败: {exc}", is_error=True)


