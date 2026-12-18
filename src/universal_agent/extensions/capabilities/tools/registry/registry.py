"""工具注册表。

三个职责，多一个都不加：**命名约束、按名查找、按需导出 schema**。

命名约束不是洁癖：OpenAI 系网关对 function name 的形状有硬要求（`^[a-zA-Z0-9_-]{1,64}$`），
MCP server 提供的工具名常常带 `.` 或中文，直接透传会在真实网关上 400。
所以注册时统一 sanitize，并保留 `original_name` 做回程映射。
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Iterable, Sequence

from universal_agent.agent.intelligence.contracts.types import ToolSchema
from universal_agent.extensions.capabilities.contracts.types import ToolDefinition

_NAME_OK = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_SANITIZE = re.compile(r"[^a-zA-Z0-9_-]+")


class ToolNameError(ValueError):
    pass


def sanitize_tool_name(raw: str) -> str:
    """把任意来源的名字压成网关能接受的形状；空结果会用 `tool` 兜底（不返回空串）。"""
    if _NAME_OK.match(raw):
        return raw
    cleaned = _SANITIZE.sub("_", raw).strip("_")
    return cleaned[:64] or "tool"


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, definition: ToolDefinition, *, replace: bool = False) -> ToolDefinition:
        name = sanitize_tool_name(definition.name)
        if name != definition.name:
            # 用 replace 而不是手写一遍字段：`ToolDefinition` 每加一个字段，手写的复制
            # 就会漏一个（漏的是默认值，不会报错，只会让新能力静默失效）。
            definition = dataclasses.replace(definition, name=name)
        if name in self._tools and not replace:
            raise ToolNameError(f"tool already registered: {name}")
        self._tools[name] = definition
        return definition

    def extend(self, definitions: Iterable[ToolDefinition], *, replace: bool = False) -> list[str]:
        return [self.register(d, replace=replace).name for d in definitions]

    def unregister(self, name: str) -> bool:
        """摘掉一个工具，返回是否真的摘掉了。

        只用于**运行时收起一组能力**（例如用户在前端点掉了"手机"）：它不改任何已有
        调用方持有的引用，只影响下一次 `schemas()`。正在跑的一轮不受影响——那一轮
        的 `tool_specs` 在 turn 开始时已经取走（`agent._drive`），中途变集合正是要避免的。
        """
        return self._tools.pop(name, None) is not None

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def require(self, name: str) -> ToolDefinition:
        definition = self._tools.get(name)
        if definition is None:
            raise KeyError(f"unknown tool: {name}")
        return definition

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._tools))

    def __len__(self) -> int:
        return len(self._tools)

    def schemas(self, only: Sequence[str] | None = None) -> list[ToolSchema]:
        """导出给模型的工具描述。`only` 用于 Skill 限制可见工具集。

        排序固定：schema 顺序变了会改变 prompt 前缀，白白打掉 provider 的缓存命中。
        """
        selected = (
            self._tools if only is None else {n: self._tools[n] for n in only if n in self._tools}
        )
        return [selected[name].schema() for name in sorted(selected)]

    def catalog(self) -> list[ToolDefinition]:
        """按名称排序的全部注册定义（供发现目录/元数据排序使用，不复制 schema）。"""
        return [self._tools[name] for name in sorted(self._tools)]

    def subset(self, names: Sequence[str]) -> ToolRegistry:
        registry = ToolRegistry()
        for name in names:
            definition = self._tools.get(name)
            if definition is not None:
                registry.register(definition)
        return registry
