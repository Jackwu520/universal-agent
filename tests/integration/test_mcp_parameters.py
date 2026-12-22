"""MCP 工具入参契约：server 给的 `inputSchema` 必须在客户端真的挡住非法调用。

审计结论里 MCP 与 Connector 是同一类问题：`inputSchema` 只用于展示，
`McpToolArgs` 是 `extra="allow"` 透传模型，于是缺必填、类型不对、枚举越界都会
顺利发出 `tools/call`。这里钉住的是：

1. **挡住且不外发**：非法参数在执行器层判成 `TOOL_INVALID_ARGUMENTS`，真实 JSON-RPC
   记录里没有 `tools/call`；合法参数原样到达 server（类型与值不被转换）。
2. **Schema 不可信**：方言白名单、对象根检查、同文档引用、远程/文件引用拒绝、
   嵌套 `$id` 仍按资源解析、`nullable` 不按 OpenAPI 语义翻译。
3. **故障隔离**：单个坏 Schema 只淘汰该工具并留下脱敏诊断，其他合法工具照常注册；
   全部不可用时注册零个工具并记 ERROR。
4. **不越权**：合法调用依旧走现有 Policy / 审批；`danger` / `source` / `always_confirm`
   等既有行为不变。
5. **既有配置语义不变**：include/exclude、required、超时/重启/关闭由既有 MCP 测试守着，
   这里在需要处做交叉验证。
"""

from __future__ import annotations

import json
import logging
import socket
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.errors import ErrorCode
from universal_agent.mcp.client import (
    McpCallResult,
    McpServerSpec,
    McpToolInfo,
    build_tool_definitions,
    load_mcp_server,
    python_server,
)
from universal_agent.model.types import ToolCallBlock
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    DangerLevel,
    PermissionMode,
    Policy,
)
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import ToolRegistry
from universal_agent.tool.stages import (
    EVENT_TOOL_PRE_EXECUTE,
    ToolCallStage,
)
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
)

SERVER = Path(__file__).parents[1] / "fixtures" / "mcp_echo_server.py"
CLIENT_LOGGER = "universal_agent.mcp.client"

REFLECT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "count": {"type": "integer", "minimum": 1},
        "mode": {"type": "string", "enum": ["fast", "slow"]},
        "nested": {
            "type": "object",
            "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
            "required": ["tags"],
            "additionalProperties": False,
        },
    },
    "required": ["text"],
    "additionalProperties": False,
}


class RecordingClient:
    """不启子进程的假 client：`call_tool` 一旦被调用就留下记录。"""

    def __init__(self, name: str = "srv") -> None:
        self.name = name
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.stderr_tail: list[str] = []

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> McpCallResult:
        self.calls.append((name, arguments))
        return McpCallResult(text=f"ok:{name}", is_error=False, raw={})


def build(
    tools: list[McpToolInfo],
    *,
    client: RecordingClient | None = None,
    prefix: str | None = None,
    danger: DangerLevel = DangerLevel.EXEC,
    danger_by_tool: dict[str, DangerLevel] | None = None,
) -> tuple[RecordingClient, list[ToolDefinition]]:
    client = client or RecordingClient()
    definitions = build_tool_definitions(
        client, tools, prefix=prefix, danger=danger, danger_by_tool=danger_by_tool
    )
    return client, definitions


def info(name: str, schema: dict[str, Any] | None) -> McpToolInfo:
    return McpToolInfo(name=name, description="", input_schema=schema)


def ctx() -> ToolContext:
    return ToolContext(session_id="s_mcp", turn=1, step=1)


def call(name: str, **arguments: Any) -> ToolCallBlock:
    return ToolCallBlock(id="c1", name=name, arguments=dict(arguments))


class ScriptedApprover:
    def __init__(self, *outcomes: ApprovalOutcome) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return self._outcomes.pop(0)


def executor_for(
    definitions: list[ToolDefinition],
    *,
    mode: PermissionMode = PermissionMode.ALLOW,
    approver: ScriptedApprover | None = None,
    bus: TypedEventBus | None = None,
) -> ToolExecutor:
    registry = ToolRegistry()
    registry.extend(definitions)
    return ToolExecutor(
        registry,
        Policy(mode=mode),
        approver=approver,
        bus=bus,
        remember_approvals=False,
        # 这些用例专测外部工具（MCP）的参数契约：显式打开管理员总开关，
        # 否则工具在准入层就被 TOOL_DENIED，根本到不了 schema 校验。
        allow_external_tools=True,
    )


# —————————————————————— 1. 参数校验 ——————————————————————


async def test_valid_arguments_execute_and_reach_the_handler() -> None:
    client, definitions = build([info("reflect", REFLECT_SCHEMA)], prefix="m")
    executor = executor_for(definitions)

    args = {"text": "hello", "count": 2, "mode": "fast", "nested": {"tags": ["a", "b"]}}
    run = await executor.run(call("m_reflect", **args), ctx())

    assert run.outcome.is_error is False, run.outcome.content
    assert run.outcome.content == "ok:reflect"
    assert client.calls == [("reflect", args)]


async def test_missing_required_argument_is_rejected_before_call() -> None:
    client, definitions = build([info("reflect", REFLECT_SCHEMA)], prefix="m")
    executor = executor_for(definitions)

    run = await executor.run(call("m_reflect", count=2), ctx())

    assert run.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "missing required property text" in run.outcome.content
    assert client.calls == []


async def test_wrong_type_is_rejected_without_coercion() -> None:
    client, definitions = build([info("reflect", REFLECT_SCHEMA)], prefix="m")
    executor = executor_for(definitions)

    for bad in ({"text": "x", "count": "2"}, {"text": 42}):
        run = await executor.run(call("m_reflect", **bad), ctx())
        assert run.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
        assert "wrong type" in run.outcome.content
    assert client.calls == []


async def test_invalid_enum_is_rejected() -> None:
    client, definitions = build([info("reflect", REFLECT_SCHEMA)], prefix="m")
    executor = executor_for(definitions)

    run = await executor.run(call("m_reflect", text="x", mode="warp"), ctx())

    assert run.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "not one of the allowed values" in run.outcome.content
    assert client.calls == []


async def test_nested_object_and_array_constraints_are_enforced() -> None:
    client, definitions = build([info("reflect", REFLECT_SCHEMA)], prefix="m")
    executor = executor_for(definitions)

    for bad, expected in (
        ({"text": "x", "nested": {}}, "missing required property tags"),
        ({"text": "x", "nested": {"tags": "not-array"}}, "wrong type"),
        ({"text": "x", "nested": {"tags": [1]}}, "wrong type"),
        ({"text": "x", "nested": {"tags": ["a"], "extra": True}}, "property is not allowed"),
        ({"text": "x", "count": 0}, "below the allowed minimum"),
    ):
        run = await executor.run(call("m_reflect", **bad), ctx())
        assert run.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS), bad
        assert expected in run.outcome.content, run.outcome.content
    assert client.calls == []


async def test_additional_properties_follow_the_declared_schema() -> None:
    client, definitions = build(
        [
            info("strict", REFLECT_SCHEMA),
            info("open", {"type": "object", "properties": {"text": {"type": "string"}}}),
        ],
        prefix="m",
    )
    executor = executor_for(definitions)

    rejected = await executor.run(call("m_strict", text="x", extra="nope"), ctx())
    assert rejected.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "property is not allowed" in rejected.outcome.content

    allowed = await executor.run(call("m_open", text="x", extra="kept"), ctx())
    assert allowed.outcome.is_error is False
    assert client.calls == [("open", {"text": "x", "extra": "kept"})]


async def test_omitted_optional_field_differs_from_explicit_null() -> None:
    client, definitions = build([info("reflect", REFLECT_SCHEMA)], prefix="m")
    executor = executor_for(definitions)

    omitted = await executor.run(call("m_reflect", text="x"), ctx())
    assert omitted.outcome.is_error is False
    assert "mode" not in client.calls[0][1]

    explicit = await executor.run(call("m_reflect", text="x", mode=None), ctx())
    assert explicit.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    # 真正到达 handler 的只有第一次缺省调用。
    assert len(client.calls) == 1


async def test_no_parameter_tool_and_empty_schema_still_work() -> None:
    client, definitions = build(
        [
            info("noargs", {"type": "object", "properties": {}}),
            info("empty", {}),
        ],
        prefix="m",
    )
    executor = executor_for(definitions)

    run = await executor.run(call("m_noargs"), ctx())
    assert run.outcome.is_error is False
    run_empty = await executor.run(call("m_empty"), ctx())
    assert run_empty.outcome.is_error is False
    # 空 Schema/未声明参数的 Schema 不额外收紧：多给的参数仍可透传。
    run_extra = await executor.run(call("m_empty", anything="goes"), ctx())
    assert run_extra.outcome.is_error is False
    assert client.calls[-1] == ("empty", {"anything": "goes"})


async def test_valid_arguments_keep_original_json_types_and_values() -> None:
    client, definitions = build([info("reflect", REFLECT_SCHEMA)], prefix="m")
    executor = executor_for(definitions)

    # 1.0 在 JSON Schema 里是合法 integer，且必须原样保持浮点（不能被转成 1）。
    run = await executor.run(call("m_reflect", text="x", count=1.0, nested={"tags": ["a"]}), ctx())
    assert run.outcome.is_error is False, run.outcome.content
    sent = client.calls[0][1]
    assert sent == {"text": "x", "count": 1.0, "nested": {"tags": ["a"]}}
    assert isinstance(sent["count"], float)


async def test_pre_execute_rewrite_is_revalidated_against_the_schema() -> None:
    bus = TypedEventBus()
    client, definitions = build([info("reflect", REFLECT_SCHEMA)], prefix="m")
    executor = executor_for(definitions, bus=bus)

    async def broken(stage: ToolCallStage) -> ToolCallStage:
        return replace(stage, arguments={"text": 42})

    bus.on(EVENT_TOOL_PRE_EXECUTE, broken)
    run = await executor.run(call("m_reflect", text="x"), ctx())

    assert run.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "pre-execute" in run.outcome.content
    assert client.calls == []


# —————————————————————— 2. Schema 安全 ——————————————————————


async def test_default_dialect_is_draft_2020_12() -> None:
    """未声明 `$schema` 时 `$defs` / `prefixItems` 等 2020-12 写法必须生效。"""
    schema = {
        "type": "object",
        "properties": {
            "pair": {"type": "array", "prefixItems": [{"type": "string"}], "items": False}
        },
        "required": ["pair"],
    }
    _, definitions = build([info("modern", schema)], prefix="m")
    assert definitions

    assert definitions[0].args_model(pair=["a"]).model_dump() == {"pair": ["a"]}
    with pytest.raises(ValidationError):
        definitions[0].args_model(pair=["a", "b"])


def test_explicit_supported_dialect_is_accepted() -> None:
    schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "properties": {"value": {"type": "string", "minLength": 2}},
        "required": ["value"],
    }
    _, definitions = build([info("legacy", schema)], prefix="m")
    assert [d.name for d in definitions] == ["m_legacy"]
    assert definitions[0].args_model(value="ok").model_dump() == {"value": "ok"}
    with pytest.raises(ValidationError):
        definitions[0].args_model(value="x")


def test_unknown_dialect_is_rejected_and_skipped(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=CLIENT_LOGGER)
    cschema = {"$schema": "https://example.test/unknown", "type": "object"}
    _, definitions = build(
        [info("bad_dialect", cschema), info("good", {"type": "object", "properties": {}})],
        prefix="m",
    )
    assert [d.name for d in definitions] == ["m_good"]
    assert "bad_dialect" in caplog.text
    assert "unsupported $schema" in caplog.text


def test_missing_or_non_object_schema_is_never_replaced_by_a_permissive_schema(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=CLIENT_LOGGER)
    _, definitions = build(
        [
            McpToolInfo(name="missing", description=""),
            McpToolInfo(
                name="not_object",
                description="",
                schema_problem="inputSchema must be a JSON object, got str",
            ),
            info("good", {"type": "object", "properties": {}}),
        ],
        prefix="m",
    )
    assert [d.name for d in definitions] == ["m_good"]
    assert "missing" in caplog.text and "inputSchema is missing" in caplog.text
    assert "not_object" in caplog.text
    assert "must be a JSON object" in caplog.text


def test_invalid_schema_syntax_is_rejected(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=CLIENT_LOGGER)
    _, definitions = build(
        [info("bad", {"type": "object", "properties": {"x": {"type": 123}}})], prefix="m"
    )
    assert definitions == []
    assert "invalid JSON Schema" in caplog.text


def test_non_object_root_schema_is_rejected(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=CLIENT_LOGGER)
    _, definitions = build([info("root_string", {"type": "string"})], prefix="m")
    assert definitions == []
    assert "root type must be 'object'" in caplog.text


def test_local_reference_resolves_and_keeps_validating() -> None:
    schema = {
        "type": "object",
        "properties": {"mode": {"$ref": "#/$defs/mode"}},
        "required": ["mode"],
        "$defs": {"mode": {"type": "string", "enum": ["a", "b"]}},
    }
    _, definitions = build([info("ref_tool", schema)], prefix="m")
    assert [d.name for d in definitions] == ["m_ref_tool"]
    assert definitions[0].args_model(mode="a").model_dump() == {"mode": "a"}
    with pytest.raises(ValidationError):
        definitions[0].args_model(mode="c")


def test_nested_id_resource_resolves_against_its_own_root() -> None:
    """嵌套 `$id` 建立独立资源：资源内的 `#/$defs/...` 按资源根解析，不误拒合法 Schema。"""
    schema = {
        "type": "object",
        "$defs": {
            "sub": {
                "$id": "https://example.test/sub",
                "$defs": {"inner": {"type": "string", "minLength": 2}},
                "type": "object",
                "properties": {"x": {"$ref": "#/$defs/inner"}},
                "required": ["x"],
            }
        },
        "properties": {"wrapped": {"$ref": "#/$defs/sub"}},
        "required": ["wrapped"],
    }
    _, definitions = build([info("nested", schema)], prefix="m")
    assert [d.name for d in definitions] == ["m_nested"]
    assert definitions[0].args_model(wrapped={"x": "ok"}).model_dump() == {"wrapped": {"x": "ok"}}
    with pytest.raises(ValidationError):
        definitions[0].args_model(wrapped={"x": "x"})


def test_remote_reference_is_rejected_and_never_fetched(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.WARNING, logger=CLIENT_LOGGER)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("remote $ref must never be fetched")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)

    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "https://example.test/schema.json"}},
    }
    _, definitions = build([info("remote", schema)], prefix="m")
    assert definitions == []
    assert "references another document" in caplog.text


def test_file_reference_never_reads_local_files(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.WARNING, logger=CLIENT_LOGGER)

    def forbidden_open(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("file:// $ref must never read local files")

    monkeypatch.setattr("builtins.open", forbidden_open)
    monkeypatch.setattr(Path, "open", forbidden_open)

    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "file:///C:/Windows/win.ini"}},
    }
    _, definitions = build([info("file_ref", schema)], prefix="m")
    assert definitions == []
    assert "references another document" in caplog.text


def test_nullable_is_not_translated_for_mcp() -> None:
    """`nullable` 是 OpenAPI 写法；MCP 用标准 JSON Schema，它只该被当未知注解忽略。"""
    schema = {"type": "object", "properties": {"token": {"type": "string", "nullable": True}}}
    _, definitions = build([info("nullable", schema)], prefix="m")
    assert [d.name for d in definitions] == ["m_nullable"]
    assert definitions[0].args_model(token="x").model_dump() == {"token": "x"}
    with pytest.raises(ValidationError):
        definitions[0].args_model(token=None)


def test_schema_is_preserved_verbatim_for_the_model() -> None:
    schema = {"type": "object", "properties": {"token": {"type": "string", "nullable": True}}}
    _, definitions = build([info("keep", schema)], prefix="m")
    assert definitions[0].parameters == schema
    assert definitions[0].parameters["properties"]["token"]["nullable"] is True


def test_validation_error_never_echoes_argument_values() -> None:
    secret = "sk-live-9f8e7d6c5b4a"
    _, definitions = build([info("reflect", REFLECT_SCHEMA)], prefix="m")
    assert definitions[0].args_model(text="ok")

    for bad in (
        {"text": 12345},
        {"text": secret, "count": secret},
        {"text": secret, "mode": secret},
    ):
        with pytest.raises(ValidationError) as caught:
            definitions[0].args_model(**bad)
        message = caught.value.errors()[0]["msg"]
        assert secret not in message
        assert "sk-live" not in message


def test_tool_metadata_is_unchanged_by_validation() -> None:
    _, definitions = build(
        [info("tap", REFLECT_SCHEMA)],
        prefix="phone",
        danger=DangerLevel.WRITE,
        danger_by_tool={"tap": DangerLevel.READ},
    )
    definition = definitions[0]
    assert definition.name == "phone_tap"
    assert definition.source == "mcp:srv"
    assert definition.danger is DangerLevel.READ
    assert definition.always_confirm is False
    with pytest.raises(ValidationError):
        definition.args_model(nothing="required-missing")


# —————————————————————— 3. 故障隔离与多工具/多 Server ——————————————————————


def test_bad_schema_only_disables_its_own_tool(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=CLIENT_LOGGER)
    _, definitions = build(
        [
            info("first", {"type": "object", "properties": {"a": {"type": "string"}}}),
            info("broken", {"type": "object", "properties": {"x": {"type": 123}}}),
            info("second", {"type": "object", "properties": {"b": {"type": "string"}}}),
        ],
        prefix="m",
    )
    assert [d.name for d in definitions] == ["m_first", "m_second"]
    assert "broken" in caplog.text
    assert definitions[0].args_model(a="x").model_dump() == {"a": "x"}
    assert definitions[1].args_model(b="y").model_dump() == {"b": "y"}


def test_each_tool_is_bound_to_its_own_schema() -> None:
    _, definitions = build(
        [
            info(
                "needs_a",
                {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]},
            ),
            info(
                "needs_b",
                {"type": "object", "properties": {"b": {"type": "integer"}}, "required": ["b"]},
            ),
        ],
        prefix="m",
    )
    first, second = definitions
    assert first.args_model(a="x").model_dump() == {"a": "x"}
    with pytest.raises(ValidationError):
        first.args_model(b=1)
    assert second.args_model(b=1).model_dump() == {"b": 1}
    with pytest.raises(ValidationError):
        second.args_model(a="x")


async def test_two_servers_do_not_pollute_each_other() -> None:
    client_a, defs_a = build(
        [
            info(
                "run",
                {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]},
            )
        ],
        client=RecordingClient("srv_a"),
    )
    client_b, defs_b = build(
        [
            info(
                "run",
                {"type": "object", "properties": {"b": {"type": "integer"}}, "required": ["b"]},
            )
        ],
        client=RecordingClient("srv_b"),
        prefix="sb",
    )
    executor = executor_for(defs_a + defs_b)

    ok_a = await executor.run(call("srv_a_run", a="x"), ctx())
    assert ok_a.outcome.is_error is False
    ok_b = await executor.run(call("sb_run", b=2), ctx())
    assert ok_b.outcome.is_error is False

    bad_a = await executor.run(call("srv_a_run", b=2), ctx())
    assert bad_a.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    bad_b = await executor.run(call("sb_run", a="x"), ctx())
    assert bad_b.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)

    assert client_a.calls == [("run", {"a": "x"})]
    assert client_b.calls == [("run", {"b": 2})]


def test_deeply_nested_schema_is_isolated_as_a_bad_tool(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """恶意/失控的深层 Schema 不能把整个装配炸掉：只淘汰它自己。"""
    caplog.set_level(logging.WARNING, logger=CLIENT_LOGGER)
    deep: Any = {"type": "string"}
    for _ in range(2000):
        deep = {"type": "object", "properties": {"child": deep}}
    _, definitions = build(
        [
            info("deep", {"type": "object", "properties": {"root": deep}}),
            info("good", {"type": "object"}),
        ],
        prefix="m",
    )
    assert [d.name for d in definitions] == ["m_good"]
    assert "deep" in caplog.text
    assert "nested too deeply" in caplog.text


def test_all_tools_rejected_reflects_empty_result_with_error_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=CLIENT_LOGGER)
    _, definitions = build(
        [
            info("bad1", {"type": "string"}),
            info("bad2", {"type": "object", "properties": {"x": {"type": 123}}}),
        ],
        prefix="m",
    )
    assert definitions == []
    assert "所有工具" in caplog.text


# —————————————————————— 4. 执行器层：不越权 ——————————————————————


async def test_valid_arguments_still_go_through_approval() -> None:
    approver = ScriptedApprover(ApprovalOutcome(approved=True))
    client, definitions = build([info("reflect", REFLECT_SCHEMA)], prefix="m")
    executor = executor_for(definitions, mode=PermissionMode.ASK, approver=approver)

    run = await executor.run(call("m_reflect", text="x"), ctx())

    assert run.outcome.is_error is False, run.outcome.content
    assert approver.requests and approver.requests[0].tool == "m_reflect"
    assert approver.requests[0].danger is DangerLevel.EXEC
    assert client.calls == [("reflect", {"text": "x"})]


async def test_denied_approval_never_reaches_the_server() -> None:
    approver = ScriptedApprover(ApprovalOutcome(approved=False))
    client, definitions = build([info("reflect", REFLECT_SCHEMA)], prefix="m")
    executor = executor_for(definitions, mode=PermissionMode.ASK, approver=approver)

    run = await executor.run(call("m_reflect", text="x"), ctx())

    assert run.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert client.calls == []


async def test_denied_by_policy_before_any_call() -> None:
    client, definitions = build([info("reflect", REFLECT_SCHEMA)], prefix="m")
    executor = executor_for(definitions, mode=PermissionMode.READONLY)

    run = await executor.run(call("m_reflect", text="x"), ctx())

    assert run.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert client.calls == []


# —————————————————————— 5. 真实 JSON-RPC 记录 ——————————————————————


def _records(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


@pytest.mark.slow
async def test_real_jsonrpc_valid_arguments_are_sent_verbatim(tmp_path: Path) -> None:
    record = tmp_path / "requests.jsonl"
    client = python_server(str(SERVER), "--record", str(record), "--bad-schemas", name="echo")
    await client.start()
    try:
        tools = await client.list_tools()
        definitions = build_tool_definitions(client, tools, prefix="m")
        executor = executor_for(definitions)
        sent = {
            "text": "hi",
            "count": 1.0,
            "mode": "fast",
            "nested": {"tags": ["a"]},
        }
        run = await executor.run(call("m_reflect", **sent), ctx())
        assert run.outcome.is_error is False, run.outcome.content
        assert json.loads(run.outcome.content) == sent

        records = _records(record)
        # 初始化协商保持原协议版本，未借本阶段升级 MCP 版本或换传输。
        init = next(r for r in records if r.get("method") == "initialize")
        assert init["params"]["protocolVersion"] == "2024-11-05"
        assert any(r.get("method") == "notifications/initialized" for r in records)
        calls = [r for r in records if r.get("method") == "tools/call"]
        assert len(calls) == 1
        assert calls[0]["params"]["name"] == "reflect"
        assert calls[0]["params"]["arguments"] == sent
        assert isinstance(calls[0]["params"]["arguments"]["count"], float)
    finally:
        await client.close()


@pytest.mark.slow
async def test_real_jsonrpc_invalid_arguments_never_send_tools_call(tmp_path: Path) -> None:
    record = tmp_path / "requests.jsonl"
    client = python_server(str(SERVER), "--record", str(record), name="echo")
    await client.start()
    try:
        tools = await client.list_tools()
        definitions = build_tool_definitions(client, tools, prefix="m")
        executor = executor_for(definitions)

        for bad in ({}, {"text": 42}):
            run = await executor.run(call("m_echo", **bad), ctx())
            assert run.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS), bad

        methods = [r.get("method") for r in _records(record)]
        assert "tools/call" not in methods
    finally:
        await client.close()


@pytest.mark.slow
async def test_real_large_single_line_response_is_not_lost_by_stream_limit() -> None:
    """单条响应超过 asyncio 默认 64 KiB 行上限时仍要读完整。

    截图类 MCP 工具（如 Windows-MCP 的 Screenshot）把整张图的 base64 放在一行
    JSON 的 `content` 里，一条消息几百 KB 起。读循环若按默认行上限抛出
    LimitOverrunError 并静默退出，调用方只能等到超时报"tools/call timed out"，
    看起来像服务端卡死。
    """
    client = python_server(str(SERVER), name="echo")
    await client.start()
    try:
        payload = "x" * 200_000
        result = await client.call_tool("echo", {"text": payload}, timeout_s=10)
        assert result.is_error is False
        assert result.text == f"echo:{payload}"
    finally:
        await client.close()


@pytest.mark.slow
async def test_real_bad_schema_tools_are_isolated_and_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=CLIENT_LOGGER)
    spec = McpServerSpec(
        name="echo",
        command=[sys.executable, str(SERVER), "--bad-schemas"],
        prefix="t",
        timeout_s=20,
        danger_by_tool={"reflect": "read"},
    )
    client, definitions = await load_mcp_server(spec)
    try:
        names = [d.name for d in definitions]
        assert names == [
            "t_echo",
            "t_fail",
            "t_picture",
            "t_mixed",
            "t_slow",
            "t_reflect",
            "t_local_ref",
            "t_draft7_tool",
            "t_nested_id",
            "t_nullable_field",
            "t_no_type",
        ]
        for bad in (
            "bad_missing",
            "bad_not_object",
            "bad_root_type",
            "bad_dialect",
            "bad_syntax",
            "bad_remote_ref",
            "bad_file_ref",
        ):
            assert bad in caplog.text, bad
        assert not any(name.startswith("t_bad_") for name in names)
        reflect = next(d for d in definitions if d.name == "t_reflect")
        assert reflect.danger is DangerLevel.READ
        assert reflect.source == "mcp:echo"
        executor = executor_for(definitions)
        ok = await executor.run(
            call("t_reflect", text="hi", count=2, nested={"tags": ["x"]}), ctx()
        )
        assert ok.outcome.is_error is False, ok.outcome.content
        rejected = await executor.run(call("t_reflect", text="hi", mode="warp"), ctx())
        assert rejected.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    finally:
        await client.close()


@pytest.mark.slow
async def test_real_all_tools_rejected_registers_nothing_and_leaks_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=CLIENT_LOGGER)
    spec = McpServerSpec(
        name="echo",
        command=[sys.executable, str(SERVER), "--bad-schemas"],
        include=["bad_missing", "bad_syntax"],
        timeout_s=20,
    )
    client, definitions = await load_mcp_server(spec)
    try:
        assert definitions == []
        assert "所有工具" in caplog.text
    finally:
        await client.close()
    assert client._proc is None


@pytest.mark.slow
async def test_real_include_exclude_still_work_with_validation(tmp_path: Path) -> None:
    spec = McpServerSpec(
        name="echo",
        command=[sys.executable, str(SERVER), "--bad-schemas"],
        prefix="t",
        include=["reflect", "local_ref", "bad_syntax"],
        exclude=["local_ref"],
        timeout_s=20,
    )
    client, definitions = await load_mcp_server(spec)
    try:
        assert [d.name for d in definitions] == ["t_reflect"]
    finally:
        await client.close()


def test_public_mcp_tool_args_alias_keeps_loose_compat_contract() -> None:
    """P3-07：公开兼容类名 `McpToolArgs` 保留且仍是 extra=\"allow\" 透传语义。"""
    from universal_agent.mcp.client import McpToolArgs

    args = McpToolArgs.model_validate({"anything": 1, "nested": {"x": True}})
    assert args.model_dump() == {"anything": 1, "nested": {"x": True}}
