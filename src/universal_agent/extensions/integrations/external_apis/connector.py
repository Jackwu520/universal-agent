"""Connector：把外部 HTTP 服务声明式地变成一个工具包。

为什么是声明式而不是"每个服务写一个 Python 类"：Connector 的职责是**描述**外部接口，
不是实现业务逻辑。声明式的好处是它能被配置、被 diff、被用户改；坏处是表达力有限——
所以复杂认证（OAuth 刷新、签名）仍需要代码，那种情况走 MCP server 而不是 Connector。

安全约束：Connector 的密钥从配置来，**永远不出现在工具结果里**。错误信息里出现 header
等于把 token 写进了模型上下文与会话日志。
"""

from __future__ import annotations

import json
from typing import Any, Literal

import httpx
from pydantic import Field

from universal_agent.agent.intelligence.contracts.types import StrictModel
from universal_agent.agent.kernel.exceptions.errors import AgentError, ErrorCode
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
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
            args_model=_passthrough_model(f"{spec.name}Args"),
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


def _passthrough_model(name: str) -> type[Any]:
    from pydantic import ConfigDict, create_model

    return create_model(name, __config__=ConfigDict(extra="allow"))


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
