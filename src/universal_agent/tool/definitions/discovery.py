"""轻量工具发现与按需加载（Context 2.0）。

设计边界：

- 只做**发现与声明选择**：`tool_search` 从已注册工具的元数据里做有界检索，
  `tool_load` 把选中的工具标记为"下一次请求提供完整参数定义"。
- 不改变权限与执行链：发现/加载不等于授权，执行器仍逐次校验参数并走 Security 审批。
- 不引入新框架：复用 ToolRegistry、ToolDefinition 元数据、ToolContext.services 回调；
  发现入口（这两个工具自身）由 Agent 在启用时注册，关闭开关即回到旧行为。
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)


class ToolSearchArgs(BaseModel):
    query: str = Field(default="", description="能力关键词；留空列目录")
    limit: int = Field(default=8, ge=1, le=20, description="最多返回条数")
    auto_load: bool = Field(
        default=False,
        description="已知工具名或命中很少时直接加载其完整定义",
    )


class ToolLoadArgs(BaseModel):
    names: list[str] = Field(
        default_factory=list,
        description="要加载的工具名列表",
    )


async def _call(fn: Any, **kwargs: Any) -> Any:
    result = fn(**kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


async def _tool_search(ctx: ToolContext, args: ToolSearchArgs) -> ToolOutcome:
    services = getattr(ctx, "services", None)
    search = services.get("tool_discover") if isinstance(services, Mapping) else None
    if not callable(search):
        return ToolOutcome(
            content="工具发现在当前运行中不可用（按需加载未启用或未装配）。",
            is_error=True,
            code=ErrorCode.TOOL_BLOCKED,
        )
    try:
        result = await _call(search, query=args.query, limit=args.limit, auto_load=args.auto_load)
    except ValueError as exc:
        return ToolOutcome(
            content=f"工具发现参数不合法：{exc}",
            is_error=True,
            code=ErrorCode.TOOL_INVALID_ARGUMENTS,
        )
    except Exception as exc:  # pragma: no cover - 防御性兜底
        return ToolOutcome(
            content=f"工具发现失败：{exc}", is_error=True, code=ErrorCode.TOOL_FAILED
        )
    if not isinstance(result, Mapping):
        return ToolOutcome(
            content="工具发现返回了无法识别的结果。", is_error=True, code=ErrorCode.TOOL_FAILED
        )
    return ToolOutcome(
        content=str(result.get("content", "")),
        is_error=bool(result.get("is_error", False)),
        code=result.get("code"),
        value=result.get("value"),
    )


async def _tool_load(ctx: ToolContext, args: ToolLoadArgs) -> ToolOutcome:
    services = getattr(ctx, "services", None)
    load = services.get("tool_load") if isinstance(services, Mapping) else None
    if not callable(load):
        return ToolOutcome(
            content="工具加载在当前运行中不可用（按需加载未启用或未装配）。",
            is_error=True,
            code=ErrorCode.TOOL_BLOCKED,
        )
    try:
        result = await _call(load, names=list(args.names))
    except ValueError as exc:
        return ToolOutcome(
            content=f"工具加载参数不合法：{exc}",
            is_error=True,
            code=ErrorCode.TOOL_INVALID_ARGUMENTS,
        )
    except Exception as exc:  # pragma: no cover - 防御性兜底
        return ToolOutcome(
            content=f"工具加载失败：{exc}", is_error=True, code=ErrorCode.TOOL_FAILED
        )
    if not isinstance(result, Mapping):
        return ToolOutcome(
            content="工具加载返回了无法识别的结果。", is_error=True, code=ErrorCode.TOOL_FAILED
        )
    return ToolOutcome(
        content=str(result.get("content", "")),
        is_error=bool(result.get("is_error", False)),
        code=result.get("code"),
        value=result.get("value"),
    )


def build_tool_search_tool() -> ToolDefinition:
    return ToolDefinition(
        name="tool_search",
        description=(
            "按关键词检索未展示的工具（返回名称与短描述）；用 tool_load 加载完整 schema，"
            "或 auto_load=true 直接加载。发现不等于授权，执行仍按权限审批。"
        ),
        args_model=ToolSearchArgs,
        handler=_tool_search,
        danger=DangerLevel.READ,
        concurrency_safe=True,
        timeout_s=10.0,
        priority=16,
        category="discovery",
        always_visible=True,
    )


def build_tool_load_tool() -> ToolDefinition:
    return ToolDefinition(
        name="tool_load",
        description=(
            "把工具设为下一次请求提供完整参数定义；不存在、已卸载或未授权时不会生效并明确说明。"
        ),
        args_model=ToolLoadArgs,
        handler=_tool_load,
        danger=DangerLevel.READ,
        concurrency_safe=False,
        timeout_s=10.0,
        priority=17,
        category="discovery",
        always_visible=True,
    )


def build_tool_discovery_tools() -> list[ToolDefinition]:
    return [build_tool_search_tool(), build_tool_load_tool()]


def ensure_tool_discovery_tools(registry: Any) -> list[str]:
    """幂等注册发现入口；返回本次新增的工具名。"""
    added: list[str] = []
    existing = set(registry.names)
    for definition in build_tool_discovery_tools():
        if definition.name not in existing:
            registry.register(definition)
            added.append(definition.name)
    return added


__all__ = [
    "ToolLoadArgs",
    "ToolSearchArgs",
    "build_tool_discovery_tools",
    "build_tool_load_tool",
    "build_tool_search_tool",
    "ensure_tool_discovery_tools",
]
