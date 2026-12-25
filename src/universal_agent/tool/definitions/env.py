"""模型可见的环境变量管理工具：`env_list` / `env_create`。

安全约定（负责人决策）：
- 模型只能看到名称、描述与「是否已填值」，**永远看不到值**；
- `env_create` 只收名称 + 描述，值由用户在设置界面或宿主 API 填写；
- 不提供 `env_set_value` / `env_delete`，也不把值注入 shell —— 否则模型经 shell
  能读到值，约定就失效了；
- 存储与校验在 `security/env_store.py`，这里只做服务取用与结果呈现。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.env_store import (
    MAX_DESCRIPTION_CHARS,
    MAX_NAME_CHARS,
    EnvVarError,
    EnvVarStore,
)
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import (
    ActionResult,
    ActionStatus,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)


class EnvNoArgs(BaseModel):
    pass


class EnvCreateArgs(BaseModel):
    name: str = Field(
        min_length=1,
        max_length=MAX_NAME_CHARS,
        description="变量名：字母/数字/下划线，以字母或下划线开头（如 OPENAI_API_KEY）",
    )
    description: str = Field(
        min_length=1,
        max_length=MAX_DESCRIPTION_CHARS,
        description="这个变量存什么、做什么用（不要写值）",
    )


def _preflight(ctx: ToolContext) -> EnvVarStore | ToolOutcome:
    store = ctx.optional("env_store", EnvVarStore)
    if store is None:
        return ToolOutcome(
            content="环境变量存储不可用（当前运行时未装配环境变量存储）。",
            is_error=True,
            code=str(ErrorCode.CONFIG_INVALID),
            value={"available": False},
        )
    return store


async def env_list(ctx: ToolContext, args: EnvNoArgs) -> ToolOutcome:
    """列出已登记的环境变量（只返回名称/描述/是否已填值，永不返回值）。"""
    del args
    store = _preflight(ctx)
    if isinstance(store, ToolOutcome):
        return store
    try:
        items = store.list_public()
    except EnvVarError as exc:
        return ToolOutcome(
            content=exc.message,
            is_error=True,
            code=str(exc.code),
            value={"available": False},
        )
    if not items:
        content = (
            "尚未登记任何环境变量。需要用户提供某个配置值时，先用 env_create 登记名称与描述，"
            "再请用户在设置或 API 中填写值（模型看不到值）。"
        )
    else:
        lines = [
            f"已登记环境变量 {len(items)} 个（只显示名称/描述/是否已填值，值不会返回给模型）："
        ]
        for item in items:
            state = "已填值" if item.get("has_value") else "未填值"
            lines.append(f"- {item.get('name')}（{state}）：{item.get('description')}")
        content = "\n".join(lines)
    return ToolOutcome(
        content=content,
        value={"count": len(items), "variables": [item for item in items]},
    )


async def env_create(ctx: ToolContext, args: EnvCreateArgs) -> ToolOutcome:
    """登记一个环境变量（只收名称 + 描述；值由用户在设置/API 填写）。"""
    store = _preflight(ctx)
    if isinstance(store, ToolOutcome):
        return store
    try:
        item = store.create(args.name, args.description)
    except EnvVarError as exc:
        return ToolOutcome(
            content=exc.message,
            is_error=True,
            code=str(exc.code),
            value={"name": args.name},
        )
    name = str(item.get("name") or args.name)
    return ToolOutcome(
        content=(
            f"已创建环境变量 {name}（当前未填值）。请告诉用户在设置或 API"
            f"（PUT /env/{name}）中填写它的值；值不会回显给模型，也不要让用户把值发在对话里。"
        ),
        action=ActionResult(status=ActionStatus.SUCCEEDED, target=name),
        value={"variable": item},
    )


def build_env_tools() -> list[ToolDefinition]:
    """环境变量管理两件套（经 `ctx.services["env_store"]`）。"""
    return [
        ToolDefinition(
            name="env_list",
            description=("列出已登记的环境变量：名称、描述与是否已填值（永不返回值）。"),
            args_model=EnvNoArgs,
            handler=env_list,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            category="env",
            timeout_s=10.0,
        ),
        ToolDefinition(
            name="env_create",
            description=(
                "登记一个环境变量（只收名称+描述；值由用户在设置/API 填写，模型永不见值）。"
                "需要用户提供 API Key 等配置值时先调用它，再请用户填写。"
            ),
            args_model=EnvCreateArgs,
            handler=env_create,
            danger=DangerLevel.WRITE,
            category="env",
            timeout_s=10.0,
        ),
    ]


__all__ = [
    "EnvCreateArgs",
    "EnvNoArgs",
    "build_env_tools",
    "env_create",
    "env_list",
]
