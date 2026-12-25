"""env 工具单测：`env_list` / `env_create`（经 `ctx.services["env_store"]`）。

覆盖：工具元数据与 schema、缺服务报错、空列表提示、创建成功与校验/重名错误、
列表只展示名称/描述/是否已填值且绝不回显值。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.env_store import EnvVarInvalid, EnvVarStore
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.definitions.env import (
    EnvCreateArgs,
    EnvNoArgs,
    build_env_tools,
    env_create,
    env_list,
)
from universal_agent.tool.types import ActionStatus, ToolContext

EXPECTED_TOOL_NAMES = {"env_list", "env_create"}


def _ctx(store: EnvVarStore | None = None) -> ToolContext:
    services: dict[str, object] = {}
    if store is not None:
        services["env_store"] = store
    return ToolContext(session_id="s1", turn=1, step=1, services=services)


def test_env_tool_set_metadata() -> None:
    defs = {item.name: item for item in build_env_tools()}
    assert set(defs) == EXPECTED_TOOL_NAMES
    assert defs["env_list"].danger is DangerLevel.READ
    assert defs["env_list"].concurrency_safe is True
    assert defs["env_create"].danger is DangerLevel.WRITE
    assert defs["env_create"].concurrency_safe is False
    for definition in defs.values():
        assert definition.category == "env"
        assert definition.source == "builtin"
        assert definition.always_visible is False
        assert definition.always_confirm is False
    # schema 必填集合与模型一致
    assert defs["env_list"].schema().parameters.get("required", []) == []
    create_params = defs["env_create"].schema().parameters
    assert set(create_params["required"]) == {"name", "description"}
    assert set(create_params["properties"]) == {"name", "description"}


async def test_env_tools_without_service_return_config_invalid() -> None:
    ctx = _ctx()
    listed = await env_list(ctx, EnvNoArgs())
    assert listed.is_error is True
    assert listed.code == str(ErrorCode.CONFIG_INVALID)
    assert "未装配" in listed.content

    created = await env_create(ctx, EnvCreateArgs(name="API_KEY", description="密钥"))
    assert created.is_error is True
    assert created.code == str(ErrorCode.CONFIG_INVALID)


async def test_env_list_empty_and_filled_states(tmp_path: Path) -> None:
    store = EnvVarStore(tmp_path)
    ctx = _ctx(store)

    empty = await env_list(ctx, EnvNoArgs())
    assert empty.is_error is False
    assert "尚未登记" in empty.content
    assert empty.value == {"count": 0, "variables": []}

    store.create("API_KEY", "第三方 API 密钥")
    store.set_value("API_KEY", "sk-very-secret-123")
    store.create("EMPTY_VAR", "还没填值")

    listed = await env_list(ctx, EnvNoArgs())
    assert listed.is_error is False
    assert "已登记环境变量 2 个" in listed.content
    assert "API_KEY（已填值）：第三方 API 密钥" in listed.content
    assert "EMPTY_VAR（未填值）：还没填值" in listed.content
    # 值绝不出现在文本或结构化结果里
    assert "sk-very-secret-123" not in listed.content
    assert listed.value is not None
    assert "sk-very-secret-123" not in str(listed.value)
    for item in listed.value["variables"]:
        assert "value" not in item

    # error 路径：存储读失败映射成错误结果
    class _FailingStore(EnvVarStore):
        def list_public(self) -> list[dict[str, object]]:
            raise EnvVarInvalid("存储损坏")

    failed = await env_list(_ctx(_FailingStore(tmp_path)), EnvNoArgs())
    assert failed.is_error is True
    assert failed.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "存储损坏" in failed.content


async def test_env_create_success_validation_and_duplicate(tmp_path: Path) -> None:
    store = EnvVarStore(tmp_path)
    ctx = _ctx(store)

    created = await env_create(
        ctx, EnvCreateArgs(name="OPENAI_API_KEY", description="OpenAI 兼容接口密钥")
    )
    assert created.is_error is False
    assert "已创建环境变量 OPENAI_API_KEY（当前未填值）" in created.content
    assert "PUT /env/OPENAI_API_KEY" in created.content
    assert "不要" in created.content
    assert created.action is not None and created.action.status is ActionStatus.SUCCEEDED
    assert created.value is not None
    assert created.value["variable"]["name"] == "OPENAI_API_KEY"
    assert created.value["variable"]["has_value"] is False

    duplicate = await env_create(ctx, EnvCreateArgs(name="OPENAI_API_KEY", description="重复创建"))
    assert duplicate.is_error is True
    assert duplicate.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "已存在" in duplicate.content

    bad_name = await env_create(ctx, EnvCreateArgs(name="bad-name", description="x"))
    assert bad_name.is_error is True
    assert bad_name.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "字母、数字、下划线" in bad_name.content

    bad_desc = await env_create(ctx, EnvCreateArgs(name="GOOD_NAME", description="   "))
    assert bad_desc.is_error is True
    assert bad_desc.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)

    # 失败创建不落盘
    assert [item["name"] for item in store.list_public()] == ["OPENAI_API_KEY"]


async def test_env_create_rejects_invalid_args_at_model_layer() -> None:
    with pytest.raises(ValueError):
        EnvCreateArgs(name="", description="x")
    with pytest.raises(ValueError):
        EnvCreateArgs(name="OK", description="x" * 201)
