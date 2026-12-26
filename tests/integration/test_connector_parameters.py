"""Connector 入参契约：声明必须真的挡住调用，而不是只写给模型看。

这一组守的是审计结论 **P2-01**：`HttpToolSpec.parameters` 曾经只是提示词里的一句话，
工具真正接受的入参由 `extra="allow"` 空模型全量放行，于是"缺必填""类型不对""枚举越界"
都会顺利发出 HTTP 请求。修完之后要钉住的是六件事：

1. **挡住**：非法参数在执行器层被判成 `TOOL_INVALID_ARGUMENTS`，handler 与网络都不发生；
2. **不误伤**：合法参数原样到达 handler（`"42"` 还是字符串、`1.0` 还是浮点、显式 `null`
   与缺省仍是两回事），Schema 里的注解（`format`/`default`/`title`）不改变参数；
3. **配置期炸**：坏 Schema、未知方言、外部 `$ref` 在**加载时**就报错，不拖到第一次调用；
4. **不联网**：远程 `$ref` 不会去下载，`file://` 不会去读本地文件，解析不了一律拒绝；
5. **不漏值**：错误文案只带字段路径与关键字，不回显参数值（那里可能有 token）；
6. **不越权**：校验发生在 policy/approval 之前，它只是让"参数形状"更明确，
   不改变危险的等级，也不替审批做决定。

最后一条容易被忽略，所以单独有用例：合法参数仍然要照章走审批。
"""

from __future__ import annotations

import socket
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from universal_agent.integration.connector import (
    ConnectorSpec,
    HttpConnector,
    HttpToolSpec,
    Method,
    load_connector,
)
from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.types import ToolCallBlock
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    DangerLevel,
    PermissionMode,
    Policy,
)
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.parameter_schema import (
    DEFAULT_DIALECT,
    ParameterSchemaError,
    compile_parameters_schema,
)
from universal_agent.tool.registry import ToolRegistry
from universal_agent.tool.stages import (
    EVENT_TOOL_PRE_EXECUTE,
    ToolCallStage,
)
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
)

BASE_URL = "https://api.example.test"

# 一份"看起来很正常"的 Schema：唯一必填字段是路径占位符，另外两个可选字段
# 分别覆盖"数字约束"与"数组约束"。
USER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "user_id": {"type": "string", "minLength": 1},
        "verbose": {"type": "boolean"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        "fields": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
    },
    "required": ["user_id"],
}


class Recorder:
    """MockTransport：任何真的发出去的请求都会在这里留下一条记录。

    "没发请求"这件事必须**可观测**：只看 `is_error` 是分不清"被拦住了"和
    "发出去了但服务端返回 400"的。
    """

    def __init__(self, payload: Any = None, status: int = 200) -> None:
        self.requests: list[httpx.Request] = []
        self._payload: Any = {"ok": True} if payload is None else payload
        self._status = status

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self._status, json=self._payload)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self.handler),
            base_url=BASE_URL,
            headers={"authorization": "Bearer sk-live-should-never-leak"},
        )


def build_tool(
    parameters: dict[str, Any],
    *,
    name: str = "get_user",
    method: Method = "GET",
    path: str = "/users/{user_id}",
    danger: DangerLevel = DangerLevel.READ,
    recorder: Recorder | None = None,
) -> tuple[ToolDefinition, HttpConnector, Recorder]:
    recorder = recorder or Recorder()
    spec = ConnectorSpec(
        id="gh",
        base_url=BASE_URL,
        tools=[
            HttpToolSpec(
                name=name,
                description="取用户",
                method=method,
                path=path,
                danger=danger,
                parameters=parameters,
            )
        ],
    )
    connector = HttpConnector(spec, client=recorder.client())
    return connector.tools()[0], connector, recorder


def ctx() -> ToolContext:
    return ToolContext(session_id="s_connector", turn=1, step=1)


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
    tool: ToolDefinition,
    *,
    mode: PermissionMode = PermissionMode.ALLOW,
    approver: ScriptedApprover | None = None,
    bus: TypedEventBus | None = None,
    allow_external_tools: bool = True,
) -> ToolExecutor:
    registry = ToolRegistry()
    registry.extend([tool])
    return ToolExecutor(
        registry,
        Policy(mode=mode),
        approver=approver,
        bus=bus,
        remember_approvals=False,
        # Connector 工具是外部工具（`requires_external_authorization`）：本文件的大多数
        # 用例专测参数契约、危险等级与审批，显式打开管理员总开关，否则调用在准入层
        # 就被 `TOOL_DENIED`，根本到不了被测的那一层。开关关闭时的拒绝见第 9 节。
        allow_external_tools=allow_external_tools,
    )


# —————————————————————— 1. 声明真的挡住了 ——————————————————————


def test_missing_required_argument_is_rejected_by_the_tool_model() -> None:
    """模型层就拒绝：缺 `user_id` 连 handler 都进不去。"""
    tool, _, _ = build_tool(USER_SCHEMA)
    with pytest.raises(ValidationError) as caught:
        tool.args_model()
    message = caught.value.errors()[0]["msg"]
    assert "missing required property user_id" in message


def test_wrong_type_is_rejected_instead_of_coerced() -> None:
    """`user_id=42` 不许被"顺手转成字符串"：模型说了整数，就是错的。"""
    tool, _, _ = build_tool(USER_SCHEMA)
    with pytest.raises(ValidationError) as caught:
        tool.args_model(user_id=42)
    assert "wrong type" in caught.value.errors()[0]["msg"]


def test_numeric_and_array_constraints_are_enforced() -> None:
    tool, _, _ = build_tool(USER_SCHEMA)
    assert tool.args_model(user_id="42", limit=1, fields=["a"]).model_dump()["limit"] == 1
    with pytest.raises(ValidationError) as below:
        tool.args_model(user_id="42", limit=0)
    assert "below the allowed minimum" in below.value.errors()[0]["msg"]
    with pytest.raises(ValidationError) as too_many:
        tool.args_model(user_id="42", fields=["a", "b", "c", "d"])
    assert "more items than allowed" in too_many.value.errors()[0]["msg"]


def test_nested_and_array_item_constraints_are_enforced() -> None:
    """嵌套对象与数组元素也要校到：只校顶层等于给嵌套结构开后门。"""
    schema = {
        "type": "object",
        "properties": {
            "user": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
                "additionalProperties": False,
            },
            "tags": {"type": "array", "items": {"type": "integer"}},
        },
        "required": ["user"],
    }
    tool, _, _ = build_tool(schema, name="nested")
    with pytest.raises(ValidationError) as missing:
        tool.args_model(user={"name": "ada"})
    assert "missing required property id" in missing.value.errors()[0]["msg"]
    with pytest.raises(ValidationError) as unknown:
        tool.args_model(user={"id": "1", "nick": "a"})
    assert "property is not allowed" in unknown.value.errors()[0]["msg"]
    with pytest.raises(ValidationError) as items:
        tool.args_model(user={"id": "1"}, tags=[1, "2"])
    assert "tags[1]" in items.value.errors()[0]["msg"]


def test_combination_keywords_are_enforced() -> None:
    """组合关键字（allOf/anyOf/oneOf/not）是"合法但少用"，更不能静默放过。"""
    schema = {
        "type": "object",
        "properties": {
            "a": {"allOf": [{"type": "integer"}, {"minimum": 10}]},
            "b": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
            "c": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
            "d": {"not": {"type": "string"}},
        },
    }
    tool, _, _ = build_tool(schema, name="combo")
    assert tool.args_model(a=10, b="x", c=1, d=1).model_dump()["a"] == 10

    for bad, hint in (
        ({"a": 9}, "below the allowed minimum"),
        ({"b": 1.5}, "anyOf"),
        ({"c": 1.5}, "oneOf"),
        ({"d": "x"}, "not"),
    ):
        with pytest.raises(ValidationError) as caught:
            tool.args_model(**{"a": 10, "b": "x", "c": 1, "d": 1, **bad})
        assert hint in caught.value.errors()[0]["msg"]


def test_declared_extra_arguments_are_allowed_but_undeclared_ones_are_not() -> None:
    """`additionalProperties` 是自由的（默认 true），但一旦写死 false 就必须生效。"""
    strict = {**USER_SCHEMA, "additionalProperties": False}
    tool, _, _ = build_tool(strict, name="strict")
    assert tool.args_model(user_id="1", limit=2).model_dump() == {"user_id": "1", "limit": 2}
    with pytest.raises(ValidationError) as caught:
        tool.args_model(user_id="1", nick="ada")
    assert "property is not allowed" in caught.value.errors()[0]["msg"]


# —————————————————————— 2. 合法参数原样到达 ——————————————————————


async def test_arguments_reach_the_handler_with_their_json_types_intact() -> None:
    """参数保真：不做类型转换、不丢字段、`null` 与缺省仍是两回事。

    这不是洁癖：`{arg}` 占位符替换用的是原始值，`"42"` 与 `42` 拼出来的 URL 一样，
    但 `"01"` 与 `1` 不一样；POST body 里 `1.0` 与 `1` 也不该被悄悄改写。
    """
    recorder = Recorder(payload={"id": 42})
    tool, connector, recorder = build_tool(USER_SCHEMA, recorder=recorder)
    raw = {
        "user_id": "007",
        "verbose": True,
        "limit": 10,
        "fields": ["a", "b"],
        "extra": {"nested": [1, 2.5, None], "s": "42"},
        "empty": None,
    }
    args = tool.args_model.model_validate(raw)
    assert args.model_dump() == raw

    outcome = await tool.handler(ctx(), args)
    assert outcome.is_error is False
    request = recorder.requests[0]
    assert request.url.path == "/users/007"
    assert request.url.params["verbose"] == "true"
    assert request.url.params["limit"] == "10"
    await connector.aclose()


async def test_missing_and_explicit_null_are_different() -> None:
    """`null` 是"给了空值"，缺省是"没给"。模型层必须能分辨，不能被压平成一样。

    HTTP 层把 `null` 编进 query 时是空值（`_call` 的既有行为，本次不动），
    所以这里只钉住"模型层没有把两者混为一谈"，以及"缺省时确实不带这个键"。
    """
    schema = {**USER_SCHEMA, "required": ["user_id", "verbal"]}
    schema["properties"] = {**USER_SCHEMA["properties"], "verbal": {"type": ["string", "null"]}}
    recorder = Recorder()
    tool, connector, recorder = build_tool(schema, recorder=recorder)

    with pytest.raises(ValidationError):
        tool.args_model(user_id="1")  # 缺了一声不吭，必填就是必填

    args = tool.args_model(user_id="1", verbal=None)
    assert args.model_dump() == {"user_id": "1", "verbal": None}
    await tool.handler(ctx(), args)
    assert "verbal" in recorder.requests[0].url.params
    await connector.aclose()


async def test_schema_defaults_are_not_filled_in() -> None:
    """`default` 是给读者看的注解，不是"你没填我替你填"——填了就等于改了模型的请求。"""
    schema = {
        "type": "object",
        "properties": {"user_id": {"type": "string"}, "limit": {"type": "integer", "default": 20}},
        "required": ["user_id"],
    }
    recorder = Recorder()
    tool, connector, recorder = build_tool(schema, recorder=recorder)
    args = tool.args_model(user_id="1")
    assert args.model_dump() == {"user_id": "1"}
    await tool.handler(ctx(), args)
    assert "limit" not in recorder.requests[0].url.params
    await connector.aclose()


async def test_annotations_do_not_change_arguments_or_raise_false_alarms() -> None:
    """`format`/`title`/`description`/`examples`/未知关键字都只是注解。

    `format` 尤其要说清楚：jsonschema 默认**不校验**它。这里断言"不校验"是刻意的——
    真要断言就得显式传 `FormatChecker`，而各家实现对 `email`/`uri` 的定义并不一致，
    拿它当硬约束只会在合法参数上误报。
    """
    schema = {
        "$comment": "注解不参与判定",
        "title": "用户",
        "type": "object",
        "properties": {
            "user_id": {"type": "string", "format": "email", "description": "不是邮箱也放行"},
            "avatar": {"type": "string", "examples": ["https://x/y.png"]},
            "channel": {"type": "string", "x-internal": True},
        },
        "required": ["user_id"],
    }
    tool, _, _ = build_tool(schema)
    raw = {"user_id": "not-an-email", "avatar": "whatever", "channel": "cli"}
    assert tool.args_model.model_validate(raw).model_dump() == raw


async def test_integer_accepts_integral_float_and_rejects_booleans() -> None:
    """`integer` 的语义按规范来：`1.0` 是整数，`"1"` 与 `true` 不是。

    `True` 尤其关键：Python 里 `isinstance(True, int)` 为真，漏掉这条的话
    `{"limit": true}` 会被当成 1 发出去。
    """
    tool, _, _ = build_tool(USER_SCHEMA)
    assert tool.args_model(user_id="1", limit=1.0).model_dump()["limit"] == 1.0
    for bad in ("1", True):
        with pytest.raises(ValidationError):
            tool.args_model(user_id="1", limit=bad)


# —————————————————————— 3. 配置期就该炸 ——————————————————————


def test_invalid_schema_is_rejected_when_the_spec_is_built() -> None:
    """`type: foo` 这种 Schema 自己就是错的，加载时就该拒绝。"""
    with pytest.raises(ValidationError) as caught:
        HttpToolSpec(name="t", description="d", path="/x", parameters={"type": "foo"})
    assert "invalid JSON Schema" in caught.value.errors()[0]["msg"]

    with pytest.raises(ValidationError):
        load_connector(
            {
                "id": "gh",
                "base_url": BASE_URL,
                "tools": [
                    {
                        "name": "t",
                        "description": "d",
                        "path": "/x",
                        "parameters": {"type": "object", "properties": "nope"},
                    }
                ],
            }
        )


def test_unknown_dialect_is_rejected_instead_of_silently_downgraded() -> None:
    """不认识 `$schema` 就拒绝。

    jsonschema 的 `validator_for()` 遇到陌生 `$schema` 会**静默按最新草案跑**，
    只给一个 DeprecationWarning。那等于"用错规则 + 报告通过"，比不校验更难发现。
    """
    for unsupported in (
        "https://example.com/custom-meta",
        "http://json-schema.org/draft-04/schema#",
    ):
        with pytest.raises(ValidationError) as caught:
            HttpToolSpec(
                name="t",
                description="d",
                path="/x",
                parameters={"$schema": unsupported, "type": "object"},
            )
        assert "unsupported $schema" in caught.value.errors()[0]["msg"]


def test_supported_dialects_are_accepted_and_recorded() -> None:
    for uri in (
        "https://json-schema.org/draft/2020-12/schema",
        "http://json-schema.org/draft-07/schema#",
        "https://json-schema.org/draft/2019-09/schema",
    ):
        compiled = compile_parameters_schema({"$schema": uri, "type": "object"}, tool="t")
        assert compiled.dialect.rstrip("#") == uri.rstrip("#")


def test_default_dialect_is_draft_2020_12() -> None:
    """没写 `$schema` 时按 2020-12 处理——这条行为必须写在测试里，否则就是口头约定。"""
    assert compile_parameters_schema({"type": "object"}, tool="t").dialect == DEFAULT_DIALECT


# —————————————————————— 4. 引用：只认同文档，不联网 ——————————————————————


def test_local_reference_resolves_and_keeps_validating() -> None:
    schema = {
        "$defs": {"user_id": {"type": "string", "minLength": 3}},
        "type": "object",
        "properties": {"user_id": {"$ref": "#/$defs/user_id"}},
        "required": ["user_id"],
    }
    tool, _, _ = build_tool(schema)
    assert tool.args_model(user_id="abc").model_dump() == {"user_id": "abc"}
    with pytest.raises(ValidationError):
        tool.args_model(user_id="ab")


def test_unresolvable_local_reference_is_rejected_at_load_time() -> None:
    with pytest.raises(ValidationError) as caught:
        HttpToolSpec(
            name="t",
            description="d",
            path="/x",
            parameters={"type": "object", "properties": {"a": {"$ref": "#/$defs/nope"}}},
        )
    assert "does not resolve" in caught.value.errors()[0]["msg"]


def test_remote_reference_is_rejected_and_never_fetched(monkeypatch: pytest.MonkeyPatch) -> None:
    """远程 `$ref` 连"尝试一下"都不许有：把 socket 连接直接掐死来证明。"""

    def forbid(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("schema resolution tried to open a network connection")

    monkeypatch.setattr(socket.socket, "connect", forbid)
    monkeypatch.setattr(socket.socket, "connect_ex", forbid)

    with pytest.raises(ValidationError) as caught:
        HttpToolSpec(
            name="t",
            description="d",
            path="/x",
            parameters={
                "type": "object",
                "properties": {"a": {"$ref": "https://schemas.example.invalid/user.json"}},
            },
        )
    assert "references another document" in caught.value.errors()[0]["msg"]


def test_file_reference_does_not_read_local_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`file://` 引用不许读盘。

    这里放了一份**真能通过校验**的 Schema 在盘上：如果实现偷偷读了它，
    这次调用就会过关；拒绝了才说明"根本没读"。

    两个层面都要盯：`Path.open`（我们自己可能走的路径）与 `builtins.open`
    （jsonschema 默认 registry 的 `file` 取指器走的就是它——它不是不读，是没机会读）。
    """
    target = tmp_path / "external.json"
    target.write_text('{"type": "string"}', encoding="utf-8")

    def forbid(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("schema resolution tried to read the local filesystem")

    monkeypatch.setattr(Path, "open", forbid)
    monkeypatch.setattr("builtins.open", forbid)

    with pytest.raises(ValidationError) as caught:
        HttpToolSpec(
            name="t",
            description="d",
            path="/x",
            parameters={"type": "object", "properties": {"a": {"$ref": target.as_uri()}}},
        )
    assert "references another document" in caught.value.errors()[0]["msg"]


def test_embedded_resource_resolution_stays_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """嵌套 `$id` 合法，且解析它不许碰网络与磁盘。

    `$id` 会建一个独立的 schema resource，资源内部的 `#/$defs/b` 按**资源根**解析，
    而不是文档根。手工按文档根走指针会把这个合法 Schema 误拒——所以有嵌套 `$id` 时
    预检让位给 jsonschema，校验器则拿一个空的 registry（没有任何取指器）。
    这里同时把 socket 与 open 打成断言失败，证明"让位"不等于"放开"。
    """
    schema = {
        "type": "object",
        "properties": {"A": {"$ref": "#/$defs/A"}},
        "$defs": {
            "A": {
                "$id": "https://schemas.example.invalid/a",
                "type": "object",
                "properties": {"x": {"$ref": "#/$defs/b"}},
                "$defs": {"b": {"type": "string"}},
            }
        },
    }

    def forbid(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("schema resolution tried to touch an external resource")

    monkeypatch.setattr(socket.socket, "connect", forbid)
    monkeypatch.setattr(socket.socket, "connect_ex", forbid)
    monkeypatch.setattr("builtins.open", forbid)

    tool, _, _ = build_tool(schema, name="embedded")
    assert tool.args_model(A={"x": "s"}).model_dump() == {"A": {"x": "s"}}
    with pytest.raises(ValidationError) as caught:
        tool.args_model(A={"x": 1})
    assert "A.x: wrong type" in caught.value.errors()[0]["msg"]


def test_anchor_reference_that_cannot_be_resolved_is_rejected_safely() -> None:
    """`#anchor` 不在加载期展开（要靠 `$anchor` 找），解析不了时也必须安全拒绝。

    它不能漏成 `TOOL_FAILED`：那读起来像"工具坏了"，而真正的原因是这个 Schema
    指向了一个不存在的地方。
    """
    tool, _, _ = build_tool(
        {"type": "object", "properties": {"a": {"$ref": "#missing-anchor"}}}, name="anchor"
    )
    with pytest.raises(ValidationError) as caught:
        tool.args_model(a=1)
    assert "reference cannot be resolved" in caught.value.errors()[0]["msg"]


# —————————————————————— 5. 报错不泄露 ——————————————————————


async def test_error_message_never_echoes_argument_values() -> None:
    """错误文案里出现参数值，等于把 token 写进模型上下文与会话日志。

    注意断言的是**模型看到的那份 content**，不是 `str(ValidationError)`：后者是调试
    用的异常字符串，pydantic 按设计会把输入整个带进去；真正会进入上下文的是执行器
    用 `loc` + `msg` 重新拼的那一句。
    """
    secret = "sk-live-9f8e7d6c5b4a"
    tool, connector, recorder = build_tool(
        {
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "count": {"type": "integer"},
                "mode": {"enum": ["safe", "fast"]},
            },
        }
    )
    executor = executor_for(tool)
    for bad in (
        {"count": secret},
        {"mode": secret},
        {"token": secret, "count": "not-a-number"},
    ):
        run = await executor.run(call(tool.name, **bad), ctx())
        assert run.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
        assert secret not in run.outcome.content
        assert "sk-live" not in run.outcome.content
    assert recorder.requests == []
    await connector.aclose()


def test_schema_itself_is_preserved_verbatim_for_the_model() -> None:
    """给模型看的 Schema 必须是**原样**的：`nullable` 只是校验时的翻译，不能写回去。"""
    schema = {
        "type": "object",
        "properties": {"note": {"type": "string", "nullable": True}},
        "required": ["note"],
    }
    tool, _, _ = build_tool(schema)
    assert tool.parameters == schema
    assert tool.args_model(note=None).model_dump() == {"note": None}


# —————————————————————— 6. 执行器层：拦住、且不越权 ——————————————————————


async def test_invalid_arguments_never_reach_the_network() -> None:
    """执行器给出的必须是 `TOOL_INVALID_ARGUMENTS`，而且一个请求都没有发出。"""
    tool, connector, recorder = build_tool(USER_SCHEMA)
    executor = executor_for(tool)

    run = await executor.run(call(tool.name, limit=5), ctx())

    assert run.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert run.outcome.is_error
    assert "missing required property user_id" in run.outcome.content
    assert recorder.requests == []
    await connector.aclose()


async def test_valid_arguments_still_go_through_approval() -> None:
    """校验只让"形状"更明确，不替审批做决定：WRITE 依旧要问。"""
    approver = ScriptedApprover(ApprovalOutcome(approved=True))
    recorder = Recorder(payload={"ok": True})
    tool, connector, recorder = build_tool(
        USER_SCHEMA,
        name="create_user",
        method="POST",
        path="/users",
        danger=DangerLevel.WRITE,
        recorder=recorder,
    )
    executor = executor_for(tool, mode=PermissionMode.ASK, approver=approver)

    run = await executor.run(call(tool.name, user_id="42", limit=3), ctx())

    assert run.outcome.is_error is False, run.outcome.content
    assert approver.requests and approver.requests[0].tool == tool.name
    assert approver.requests[0].danger is DangerLevel.WRITE
    assert recorder.requests[0].method == "POST"
    assert recorder.requests[0].content == b'{"user_id":"42","limit":3}'
    await connector.aclose()


async def test_pre_execute_rewrite_is_revalidated_against_the_schema() -> None:
    """钩子改写参数后要重新过 Schema：钩子也是代码，也会写坏字段。"""
    bus = TypedEventBus()
    tool, connector, recorder = build_tool(USER_SCHEMA)
    executor = executor_for(tool, bus=bus)

    async def broken(stage: ToolCallStage) -> ToolCallStage:
        return replace(stage, arguments={"user_id": 42})

    bus.on(EVENT_TOOL_PRE_EXECUTE, broken)
    run = await executor.run(call(tool.name, user_id="42"), ctx())

    assert run.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert "pre-execute" in run.outcome.content
    assert recorder.requests == []
    await connector.aclose()


async def test_denied_by_policy_before_any_http_call() -> None:
    """DENY 与参数校验的先后顺序无关：被拒的调用同样不许发请求。"""
    tool, connector, recorder = build_tool(
        USER_SCHEMA, name="create_user", method="POST", path="/users", danger=DangerLevel.WRITE
    )
    executor = executor_for(tool, mode=PermissionMode.READONLY)

    run = await executor.run(call(tool.name, user_id="42"), ctx())

    assert run.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert recorder.requests == []
    await connector.aclose()


# —————————————————————— 7. 现有配置不回归 ——————————————————————


async def test_tool_without_parameters_still_works() -> None:
    """不写 `parameters` 的老配置必须照旧能用：默认是"任意对象"。"""
    recorder = Recorder(payload={"ok": True})
    tool, connector, recorder = build_tool({"type": "object", "properties": {}}, recorder=recorder)
    assert tool.args_model().model_dump() == {}
    # 没声明字段就等于没约束：多给的参数照旧透传（老配置的行为不能被"顺手收紧"）。
    assert tool.args_model(anything="goes").model_dump() == {"anything": "goes"}

    outcome = await tool.handler(ctx(), tool.args_model())
    assert outcome.is_error is False
    assert len(recorder.requests) == 1
    await connector.aclose()


def test_load_connector_keeps_the_declared_schema_verbatim() -> None:
    """配置文件这条路也必须原样保留 Schema——`test_schema_keeps_external_parameters_verbatim`
    守的是 `ToolDefinition`，这里守的是 `load_connector`。"""
    raw = {
        "id": "gh",
        "base_url": BASE_URL,
        "headers": {"authorization": "Bearer x"},
        "tools": [
            {
                "name": "get_user",
                "description": "取用户",
                "path": "/users/{user_id}",
                "parameters": USER_SCHEMA,
            }
        ],
    }
    connector = load_connector(raw)
    assert connector.spec.tools[0].parameters == USER_SCHEMA
    assert connector.tools()[0].parameters == USER_SCHEMA


def test_argument_named_like_a_keyword_is_not_swallowed() -> None:
    """参数名可能就叫 `nullable` / `$ref` / `default`。

    归一化与引用扫描都在 Schema 上递归，一不留神就会把 `properties` 里的**名字**
    当成关键字：`properties: {"nullable": {...}}` 里的 `nullable` 是参数名。
    这类 bug 的症状是"这个参数永远校验不到"，比报错难查得多。
    """
    schema = {
        "type": "object",
        "properties": {
            "nullable": {"type": "string"},
            "$ref": {"type": "integer"},
            "default": {"type": "boolean"},
            "enum": {"type": "string", "nullable": True},
        },
    }
    tool, _, _ = build_tool(schema, name="weird_names")
    raw = {"nullable": "x", "$ref": 1, "default": True}
    assert tool.args_model.model_validate(raw).model_dump() == raw

    with pytest.raises(ValidationError) as caught:
        tool.args_model(nullable=1)
    assert "nullable: wrong type" in caught.value.errors()[0]["msg"]

    # 名为 `enum` 的参数上写的 `nullable: true` 仍然要生效（它那一层是 Schema）。
    assert tool.args_model(enum=None).model_dump() == {"enum": None}


def test_compile_rejects_a_non_object_schema() -> None:
    with pytest.raises(ParameterSchemaError):
        compile_parameters_schema(["not", "an", "object"], tool="t")  # type: ignore[arg-type]


# —————————————————————— 8. 危险等级声明与权限判定一致 ——————————————————————


def test_danger_defaults_follow_the_http_method() -> None:
    """漏写 `danger` 时按方法推导：GET=READ，其余方法一律 EXEC。"""
    read = HttpToolSpec(name="get_user", description="d", path="/users")
    assert read.danger is DangerLevel.READ
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        spec = HttpToolSpec(name="mutate", description="d", method=method, path="/users")
        assert spec.danger is DangerLevel.EXEC, method


def test_explicit_danger_is_respected_for_non_get() -> None:
    """显式声明优先：配置作者写 `danger: read` 是一个明确的选择，不被覆盖。"""
    spec = HttpToolSpec(
        name="mutate", description="d", method="POST", path="/users", danger=DangerLevel.READ
    )
    assert spec.danger is DangerLevel.READ


async def test_undeclared_non_get_danger_asks_and_fails_closed_without_approver() -> None:
    """未声明 danger 的 DELETE 推导为 EXEC：ASK 下无审批器必须 fail-closed，
    有审批器时请求带真实危险等级，两步都不发 HTTP 请求或被拒绝。"""
    recorder = Recorder(payload={"ok": True})
    spec = ConnectorSpec(
        id="gh",
        base_url=BASE_URL,
        tools=[
            HttpToolSpec(
                name="delete_user",
                description="删除用户",
                method="DELETE",
                path="/users/{user_id}",
                parameters=USER_SCHEMA,
            )
        ],
    )
    connector = HttpConnector(spec, client=recorder.client())
    tool = connector.tools()[0]
    assert tool.danger is DangerLevel.EXEC

    no_approver = executor_for(tool, mode=PermissionMode.ASK, approver=None)
    denied = await no_approver.run(call(tool.name, user_id="42"), ctx())
    assert denied.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert recorder.requests == []

    approver = ScriptedApprover(ApprovalOutcome(approved=True))
    with_approver = executor_for(tool, mode=PermissionMode.ASK, approver=approver)
    allowed = await with_approver.run(call(tool.name, user_id="42"), ctx())
    assert allowed.outcome.is_error is False, allowed.outcome.content
    assert approver.requests and approver.requests[0].danger is DangerLevel.EXEC
    assert recorder.requests and recorder.requests[0].method == "DELETE"
    await connector.aclose()


async def test_invalid_arguments_are_rejected_before_danger_or_approval() -> None:
    """非法参数先被 Schema 挡住：不进入审批流程，也不发请求。"""
    recorder = Recorder()
    spec = ConnectorSpec(
        id="gh",
        base_url=BASE_URL,
        tools=[
            HttpToolSpec(
                name="create_user",
                description="创建用户",
                method="POST",
                path="/users",
                parameters=USER_SCHEMA,
            )
        ],
    )
    connector = HttpConnector(spec, client=recorder.client())
    tool = connector.tools()[0]
    approver = ScriptedApprover()
    executor = executor_for(tool, mode=PermissionMode.ASK, approver=approver)

    run = await executor.run(call(tool.name, limit=5), ctx())

    assert run.outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert approver.requests == []
    assert recorder.requests == []
    await connector.aclose()


# —————————————————————— 9. 外部工具授权（F-15） ——————————————————————


def test_connector_tools_declare_external_authorization() -> None:
    """Connector 请求发往 UA 之外并携带配置里的凭据，必须与 MCP 工具一样打上外部标记。"""
    tool, _, _ = build_tool(USER_SCHEMA)
    assert tool.requires_external_authorization is True

    loaded = load_connector(
        {
            "id": "gh",
            "base_url": BASE_URL,
            "tools": [
                {
                    "name": "get_user",
                    "description": "取用户",
                    "path": "/users/{user_id}",
                    "parameters": USER_SCHEMA,
                }
            ],
        }
    )
    assert loaded.tools()[0].requires_external_authorization is True


async def test_connector_call_is_denied_while_external_tools_are_not_authorized() -> None:
    """外部工具授权关闭（默认）时调用被拒：ALLOW 档也不能放行，且一个请求都不发。"""
    recorder = Recorder()
    tool, connector, recorder = build_tool(USER_SCHEMA, recorder=recorder)
    executor = executor_for(tool, allow_external_tools=False)

    run = await executor.run(call(tool.name, user_id="42"), ctx())

    assert run.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert run.outcome.is_error is True
    assert run.decision.rule == "external-authorization"
    assert recorder.requests == []
    await connector.aclose()


async def test_connector_call_runs_after_external_tools_are_authorized() -> None:
    """显式授权后，同一个 connector 工具的调用照常到达网络。"""
    recorder = Recorder(payload={"id": 42})
    tool, connector, recorder = build_tool(USER_SCHEMA, recorder=recorder)
    executor = executor_for(tool, allow_external_tools=True)

    run = await executor.run(call(tool.name, user_id="42"), ctx())

    assert run.outcome.is_error is False, run.outcome.content
    assert len(recorder.requests) == 1
    assert recorder.requests[0].url.path == "/users/42"
    await connector.aclose()
