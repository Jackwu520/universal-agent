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
from enum import StrEnum
from typing import Any, TypeVar

from pydantic import BaseModel, Field

from universal_agent.agent.intelligence.contracts.types import (
    JsonValue,
    StrictModel,
    ToolSchema,
    WidgetBlock,
)
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.cancel import CancelToken
from universal_agent.security.policy.permission import DangerLevel

T = TypeVar("T")


class ActionStatus(StrEnum):
    """一次动作的结局。五个值不是"错误分类"，而是**五种不同的下一步**。

    只有把它们分开，模型才知道该重试、该换目标、还是该告诉用户"灯没反应"：

    - `SUCCEEDED` —— 做到并且确认了；
    - `FAILED` —— 命令本身没被接受（参数错、目标类型不匹配、后端拒绝），重试同样的调用没用；
    - `UNREACHABLE` —— 目标不可达（设备离线、主机不通），等一会儿再试或换目标；
    - `TIMEOUT` —— 发出去了但没等到回应，**结果未知**，不能假设失败也不能假设成功；
    - `MISMATCH` —— 命令被接受了、也确实执行了，但观察到的状态不是期望的
      （例如门锁卡住：unlock 返回成功，状态仍是 locked）。这一种最危险：
      它看起来成功了，实际没有。

    `is_error` 只说"是不是坏消息"，`ActionStatus` 说"坏在哪一步"。
    """

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNREACHABLE = "unreachable"
    TIMEOUT = "timeout"
    MISMATCH = "mismatch"


class ActionResult(StrictModel):
    """动作结果的结构化形态。

    它回答三个问题，缺一个模型就得靠猜：

    1. **做了什么**（`target`）—— 模型可能同时管着十个灯，不能只看"成功了"；
    2. **成没成**（`status`）—— 见 `ActionStatus`；
    3. **现在是什么样**（`observed`）—— 动作后的实际状态。没有它，"成功"只是后端的自述，
       而家居设备最常见的故障恰好是"命令收到了但没动"。

    `observed` 是**该目标**的状态快照，不是整个世界的：整个世界由工具的 `value` 携带。
    """

    status: ActionStatus
    target: str | None = None
    observed: dict[str, JsonValue] | None = None
    detail: str | None = None

    @property
    def ok(self) -> bool:
        return self.status is ActionStatus.SUCCEEDED


class ToolImage(StrictModel):
    """工具要**给模型看**的一张图。

    **只存路径，不存字节**：一张 1080p 截图 base64 之后是 3~4MB，一旦进 JSONL
    就会让日志按 GB 增长，而且每次会话重放都要把它重新塞进上下文。
    真正的编码发生在发请求那一刻（`openai_compat` 读到 `file://` 再转 data URL）。

    为什么要有这个东西：手机世界里"这一屏是什么"没法完全用文字表达——自绘界面、
    WebView、视频、纯图标网格在控件树里都是空的。工具能返回图，模型才有第二种证据。
    """

    path: str = Field(description="图片的绝对路径；也接受 file:// URL")
    media_type: str = "image/jpeg"
    caption: str = Field(default="", description="一句话说明这张图是什么，会跟在图片前面")


class ToolOutcome(StrictModel):
    """工具执行结果。

    `content` 是喂回模型的文本；`value` 是给 UI / 后续步骤的结构化载荷。
    两者分开是因为模型需要的是可读摘要，而前端需要的是可渲染的数据——用同一份会两头不讨好。

    `action` 是可选的动作级结论。只读工具（`read_file`）不需要它；
    凡是有副作用、且"发出去了不等于生效了"的动作都应该填。

    `images` 是**给模型看**的附图，与 `content` 一起构成这一次调用的完整结果。
    空列表是常态：绝大多数工具的输出本来就是文字。

    `widgets` 正相反——是**只给人看**的内联图表，不进模型上下文。
    """

    content: str
    is_error: bool = False
    code: str | None = None
    value: JsonValue = None
    action: ActionResult | None = None
    images: list[ToolImage] = Field(default_factory=list)
    # 只给 UI 的内联图表。与 images 分开：图片要发给模型看，图表只给人看。
    widgets: list[WidgetBlock] = Field(default_factory=list)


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


def _drop_root_docstring(schema: dict[str, Any]) -> dict[str, Any]:
    """去掉 pydantic 从类 docstring 生成的根 `description`。

    只动根，不动 `properties` 里各字段的 description——那些是参数说明，模型要用；
    根上那一份是类注释，讲的是"为什么这么设计"，属于维护者文档。
    """
    schema.pop("description", None)
    return schema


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
    # 按**参数**细粒度判定并行，用于"工具整体非并发安全，但某些参数组合安全"的场景
    # （如 `task(readonly=true)` 可并行、`task` 写任务仍串行）。None = 只看 concurrency_safe。
    # 它只放宽"这一批能不能并行"的判定，权限/审批/合法性校验仍逐次执行，安全底线不降级。
    # 返回 True 仍需满足 danger 与策略放行（见 executor._parallelizable）。
    parallel_when: Callable[[dict[str, JsonValue]], bool] | None = None
    # 按**参数**细化危险等级，用于"工具整体有副作用，但某些参数组合是纯读"的场景
    # （如 `task(readonly=true)` 派发只读子代理，派发动作本身不写）。None = 用静态 danger。
    # 降级只在工具明确声明时发生；子代理内部的写操作仍由它自己的执行层按权限档位拦截，
    # 这里降的是"派发"这一动作，不是放行子代理去写。
    danger_when: Callable[[dict[str, JsonValue]], DangerLevel] | None = None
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
    # 这个能力作用于哪类实体（"light" / "lock" / "sensor"）。None = 不针对具体实体。
    # 它只用于校验与呈现：让"给灯调亮度"不会误伤到锁，也让 UI 知道该画哪种控件。
    # 注意它是**类型**不是**实例**——实例通过参数里的 target 传，否则十个灯就要十个工具。
    target_type: str | None = None
    # 归属的世界（"computer" / "home" / "mock"）。None = 与设备无关的内置工具。
    # 它只做分组与策略作用域，不改变执行方式（见 ARCHITECTURE_PROPOSAL §6）。
    world: str | None = None
    # —— 工具发现/按需加载的注册元数据（Context 2.0）——
    # 这些字段只描述"在发给模型的工具列表里怎么排序/是否常驻"，不改变权限与执行：
    # 执行器仍按注册表校验参数并逐次走 Security 策略。
    # `priority` 越小越先保留；`always_visible` 的工具在按需发现模式下也常驻声明；
    # `category` 用于能力目录的粗分组（与发现搜索的 tags 一起使用）。
    priority: int = 50
    category: str = "general"
    always_visible: bool = False

    def schema(self) -> ToolSchema:
        # `parameters` 有值（MCP / Connector 自带）就用它，原样透传：那是服务端的契约，
        # 我们不做裁剪。没有才从 args_model 推导，而推导出来的 schema 必须**去掉根
        # description**——pydantic 会把类的 docstring 塞到那里，而那里是写给维护者的
        # （"为什么不再要求模型算中心点""9B 模型实测会算错"），模型读了只有 token 成本。
        # 实测 33 个工具里 14 个中招，合计 2,632 字符；同一批事实在工具 `description`
        # 里已经说过了，那是模型真正读的地方。
        if self.parameters is not None:
            return ToolSchema(
                name=self.name, description=self.description, parameters=self.parameters
            )
        return ToolSchema(
            name=self.name,
            description=self.description,
            parameters=_drop_root_docstring(self.args_model.model_json_schema()),
        )


class ToolError(Exception):
    """工具内部抛出的可归因错误。`code` 必须是 `ErrorCode` 里的闭集成员。"""

    def __init__(self, message: str, *, code: ErrorCode = ErrorCode.TOOL_FAILED) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
