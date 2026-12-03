"""Tool 的数据契约。

工具不是"一个可以被调用的函数"，而是四件东西的绑定：

    name + 描述 + 参数模型 + 危险等级

少任何一件都会出问题：没有参数模型就只能手写 JSON Schema 校验（一定写漏）；没有危险等级，
权限层就只能按工具名硬编码白名单（一定遗漏）。所以 `ToolDefinition` 把它们绑在一起，
注册工具时**无法**只注册其中一部分。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, TypeVar

from pydantic import BaseModel

from universal_agent.kernel.cancel import CancelToken
from universal_agent.kernel.errors import ErrorCode
from universal_agent.llm.types import JsonValue, StrictModel, ToolSchema
from universal_agent.policy.permission import DangerLevel

T = TypeVar("T")


class ToolOutcome(StrictModel):
    """工具执行结果。

    `content` 是喂回模型的文本；`value` 是给 UI / 后续步骤的结构化载荷。
    两者分开是因为模型需要的是可读摘要，而前端需要的是可渲染的数据——用同一份会两头不讨好。
    """

    content: str
    is_error: bool = False
    code: str | None = None
    value: JsonValue = None


@dataclass(slots=True)
class ToolContext:
    """工具执行时能看到的运行时上下文。

    `services` 是刻意保留的服务袋：工具是插件，不能反过来 import 具体实现，
    否则内置工具与扩展工具就有了两套依赖规则，扩展点立刻变成特例。
    """

    session_id: str
    turn: int
    step: int
    cancel: CancelToken | None = None
    services: Mapping[str, object] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def require(self, key: str, typ: type[T]) -> T:
        value = self.services.get(key)
        if not isinstance(value, typ):
            raise LookupError(f"service {key!r} of type {typ.__name__} is not available")
        return value

    def optional(self, key: str, typ: type[T]) -> T | None:
        value = self.services.get(key)
        return value if isinstance(value, typ) else None


ToolHandler = Callable[[ToolContext, Any], Awaitable[ToolOutcome]]


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: ToolHandler
    danger: DangerLevel = DangerLevel.READ
    # 并行执行的唯一依据：这个工具不会与同批次的其它工具互相干扰。
    # 默认 False 是刻意的（P-005 fail-closed）——猜错的代价是数据竞争，而不是慢一点。
    concurrency_safe: bool = False
    timeout_s: float | None = 120.0
    source: str = "builtin"
    # 外部来源（MCP server / Connector）自带 JSON Schema，且往往比 pydantic 生成的更贴近服务端约束。
    # 有它就用它，没有才从 args_model 推导——两条路径只能有一条生效，否则模型看到的和校验用的不一致。
    parameters: dict[str, Any] | None = None
    # 结果的**结构契约**（可选）。有它，`ToolOutcome.value` 会被校验并按它渲染；
    # 没有就保持自由 JSON。这是"观察"能被结构化表达的落点：截图、UI 树、设备状态
    # 都不该挤进 content 的一段文字里，否则前端只能按工具名硬编码。
    output_model: type[BaseModel] | None = None
    # 高风险动作：即使本 turn 内已经批准过同名工具，也要再问一次。
    # 不是"更危险"的同义词——`danger` 描述后果强度，这个描述"能否复用一次授权"。
    always_confirm: bool = False
    # 结果超长时是否落盘。默认可以；`read_file` 这类**本身可分页**的工具要关掉它——
    # 否则模型读一次落盘文件，读到的结果又被落盘一次，永远拿不到全文。
    spillable: bool = True
    # 归属的世界（"computer" / "home" / "mock"）。None = 与设备无关的内置工具。
    # 它只做分组与策略作用域，不改变执行方式（见 ARCHITECTURE_PROPOSAL §6）。
    world: str | None = None

    def schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            parameters=self.parameters or self.args_model.model_json_schema(),
        )


class ToolError(Exception):
    """工具内部抛出的可归因错误。`code` 必须是 `ErrorCode` 里的闭集成员。"""

    def __init__(self, message: str, *, code: ErrorCode = ErrorCode.TOOL_FAILED) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
