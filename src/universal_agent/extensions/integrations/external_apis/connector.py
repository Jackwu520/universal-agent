"""Connector：把外部 HTTP 服务声明式地变成一个工具包。

为什么是声明式而不是"每个服务写一个 Python 类"：Connector 的职责是**描述**外部接口，
不是实现业务逻辑。声明式的好处是它能被配置、被 diff、被用户改；坏处是表达力有限——
所以复杂认证（OAuth 刷新、签名）仍需要代码，那种情况走 MCP server 而不是 Connector。

安全约束：Connector 的密钥从配置来，**永远不出现在工具结果里**。错误信息里出现 header
等于把 token 写进了模型上下文与会话日志。

`HttpToolSpec.parameters` 是**契约**，不是说明书：它既是给模型看的入参说明，也是调用入口
上的真校验（见 `parameter_schema`）。两边用同一份 Schema，才不会出现"提示词里写着必填、
实际缺了也照发请求"这种自相矛盾。
"""

from __future__ import annotations

import json
from typing import Any, Literal

import httpx
from pydantic import (
    ConfigDict,
    Field,
    ValidationInfo,
    create_model,
    field_validator,
    model_validator,
)

from universal_agent.agent.intelligence.contracts.types import StrictModel
from universal_agent.agent.kernel.exceptions.errors import AgentError, ErrorCode
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.integrations.external_apis.parameter_schema import (
    compile_parameters_schema,
)
from universal_agent.security.policy.permission import DangerLevel

Method = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]


class ConnectorError(AgentError):
    code = ErrorCode.CONNECTOR_ERROR


class HttpToolSpec(StrictModel):
    name: str
    description: str
    method: Method = "GET"
    # `{arg}` 占位符从参数里取值并做 URL 编码；剩下的参数按方法落到 query 或 body。
    path: str
    danger: DangerLevel = DangerLevel.READ
    parameters: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )

    @field_validator("parameters")
    @classmethod
    def _check_schema(cls, value: dict[str, Any], info: ValidationInfo) -> dict[str, Any]:
        """加载期就把 Schema 编译一遍。

        坏 Schema 是**配置错误**，应该在启动时就炸，而不是等到模型第一次调用才暴露——
        那时候错误会被读成"这个工具不好使"，排查方向从一开始就错了。
        """
        compile_parameters_schema(value, tool=str(info.data.get("name", "connector tool")))
        return value


class ConnectorSpec(StrictModel):
    id: str
    base_url: str
    description: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_s: float = 30.0
    tools: list[HttpToolSpec] = Field(default_factory=list)


class HttpConnector:
    def __init__(
        self,
        spec: ConnectorSpec,
        *,
        client: httpx.AsyncClient | None = None,
        max_response_chars: int = 20_000,
    ) -> None:
        self._spec = spec
        self._max = max_response_chars
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=spec.base_url,
            headers=spec.headers,
            timeout=spec.timeout_s,
        )

    @property
    def spec(self) -> ConnectorSpec:
        return self._spec

    def tools(self) -> list[ToolDefinition]:
        return [self._tool(spec) for spec in self._spec.tools]

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _tool(self, spec: HttpToolSpec) -> ToolDefinition:
        async def handler(ctx: ToolContext, args: Any) -> ToolOutcome:
            return await self._call(spec, args.model_dump())

        return ToolDefinition(
            name=f"{self._spec.id}_{spec.name}",
            description=f"{spec.description} ({spec.method} {spec.path})",
            args_model=_args_model(
                f"{spec.name}Args", spec.parameters, tool=f"{self._spec.id}.{spec.name}"
            ),
            handler=handler,
            danger=spec.danger,
            concurrency_safe=spec.method == "GET",
            parameters=spec.parameters,
            source=f"connector:{self._spec.id}",
        )

    async def _call(self, spec: HttpToolSpec, arguments: dict[str, Any]) -> ToolOutcome:
        remaining = dict(arguments)
        path = spec.path
        for key in list(remaining):
            placeholder = "{" + key + "}"
            if placeholder in path:
                value = remaining.pop(key)
                path = path.replace(placeholder, _quote(value))
        try:
            response = await self._client.request(
                spec.method,
                path,
                params=remaining if spec.method == "GET" else None,
                json=remaining if spec.method != "GET" and remaining else None,
            )
        except httpx.HTTPError as exc:
            raise ConnectorError(
                f"{self._spec.id}.{spec.name} failed: {type(exc).__name__}",
                details={"path": path},
                cause=exc,
            ) from exc

        body = response.text
        if len(body) > self._max:
            body = body[: self._max] + f"\n…[{len(response.text) - self._max} chars omitted]"
        pretty = _pretty(body)
        return ToolOutcome(
            content=f"HTTP {response.status_code}\n{pretty}",
            is_error=response.status_code >= 400,
            code=str(ErrorCode.CONNECTOR_ERROR) if response.status_code >= 400 else None,
            value={"status": response.status_code},
        )


def _args_model(name: str, parameters: dict[str, Any], *, tool: str) -> type[Any]:
    """生成一个**什么都不声明**、但会先过 JSON Schema 的参数模型。

    "什么都不声明"是刻意的：`_call()` 依赖参数的原始类型（`{arg}` 占位符替换、
    GET 的 query 编码、POST 的 JSON body），让 pydantic 去声明字段就等于让它在校验
    阶段顺手做类型转换——`"42"` 变成 `42`、`1.0` 变成 `1`，发出去的请求已经和模型
    说的不是一回事了。所以字段表留空、`extra="allow"` 逐字透传，校验交给
    before-validator 里的 JSON Schema，两件事各归各。
    """
    compiled = compile_parameters_schema(parameters, tool=tool)

    def _check(cls: Any, value: Any) -> Any:
        # 抛的是 `InvalidArgumentsError`（`ValueError` 子类）：pydantic 会把它包成
        # `ValidationError`，执行器据此返回 TOOL_INVALID_ARGUMENTS 并**拒绝执行**，
        # 因此 handler 与 HTTP 请求都不会发生。
        compiled.validate(value)
        return value

    # `__validators__` 在 pydantic 的类型里写的是 `AnyCallable`，而
    # `model_validator()` 返回的是 `PydanticDescriptorProxy`（运行时才算"可调用"）。
    # 用 `Any` 装一次，比在这个位置挂一个 type: ignore 更不容易误导后来人。
    guards: dict[str, Any] = {
        "check_parameters": model_validator(mode="before")(_check),
    }

    return create_model(
        name,
        __config__=ConfigDict(extra="allow"),
        __validators__=guards,
    )


def _quote(value: Any) -> str:
    from urllib.parse import quote

    return quote(str(value), safe="")


def _pretty(body: str) -> str:
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, ValueError):
        return body
    return json.dumps(parsed, ensure_ascii=False, indent=2)


def load_connector(raw: dict[str, Any], *, client: httpx.AsyncClient | None = None) -> HttpConnector:
    return HttpConnector(ConnectorSpec.model_validate(raw), client=client)
