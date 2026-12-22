"""LLM 数据契约。

三条与 provider 无关的硬约定（照抄 DSH，理由写在这里，避免以后被"简化"掉）：

1. **只有 `stream()`，没有 `chat()`。** 完整消息是流折叠的产物。如果先有 `chat()`，
   流式就会变成"伪流式"（先拿全量再切片），token 级取消与首字延迟全都会失效。
2. **7 种 chunk。** `block-start / text-delta / reasoning-delta / tool-call-delta / block-end /
   usage / finish`。少一种，UI 或折叠器就得靠猜。
3. **`usage` 必须先于 `finish`。** 折叠器取最后一条 usage；顺序反了就没法在结束前上报成本。

`Usage` 的四个字段**互斥且不重叠**：`input_tokens` 只算未命中缓存的输入，缓存命中/写入单列。
OpenAI 的 `prompt_tokens` 含缓存，换算在 `openai_compat` 里做减法（见 `usage_schema`）。
"""

from __future__ import annotations

import uuid
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# PEP 695 命名递归类型：pydantic 只在有名字的递归别名上做惰性解析，
# `MyAlias = ... | list["MyAlias"]` 的隐式写法会在建模型时递归爆栈。
type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None


class StrictModel(BaseModel):
    """核心类型禁止未知字段：多出来的字段通常意味着适配器写错了，静默忽略会掩盖 bug。"""

    model_config = ConfigDict(extra="forbid")


# —————————————————————————— 内容块 ——————————————————————————


class TextBlock(StrictModel):
    type: Literal["text"] = "text"
    text: str


class ReasoningBlock(StrictModel):
    """思维链。**只在流中与日志里存在，不回传给 provider**（多数 API 不接受它）。"""

    type: Literal["reasoning"] = "reasoning"
    text: str


class ToolCallBlock(StrictModel):
    type: Literal["tool_call"] = "tool_call"
    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    # 模型给出非法 JSON 时保留原文并把错误交给 Tool Runtime 判定（INVALID_ARGUMENTS），
    # 而不是在这里抛异常：让模型自己改参数，比整个 step 失败更划算。
    arguments_error: str | None = None


class ImageBlock(StrictModel):
    type: Literal["image"] = "image"
    media_type: str
    data_base64: str | None = None
    url: str | None = None


class WidgetBlock(StrictModel):
    """**只给 UI 看**的内联图表。

    与 `ImageBlock` 的区别：图片要编码后发给模型（"看这一屏"），widget 是给人看的
    成品图表——模型看不到 markup，也不会为它付 token。`openai_compat` 只序列化
    `ToolResultMessage.text` 与 `.images`，所以 widget 天然不会进请求。
    """

    type: Literal["widget"] = "widget"
    format: Literal["svg", "html"] = "svg"
    title: str = ""
    markup: str


type ContentBlock = Annotated[
    TextBlock | ReasoningBlock | ToolCallBlock | ImageBlock | WidgetBlock,
    Field(discriminator="type"),
]


# —————————————————————————— 消息 ——————————————————————————


class FinishReason(StrEnum):
    STOP = "stop"
    TOOL_CALLS = "tool_calls"
    MAX_TOKENS = "max_tokens"
    ABORTED = "aborted"
    ERROR = "error"


class Usage(StrictModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # 推理（思维链）token 的**拆分视图**：已包含在 `output_tokens` 内，不参与 `total()`，
    # 否则同一份输出会被计两次。默认 0 = 未知/该口径不拆分（anthropic）。
    reasoning_tokens: int = 0

    def total(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
        )


class SystemMessage(StrictModel):
    role: Literal["system"] = "system"
    content: list[TextBlock] = Field(default_factory=list)

    @property
    def text(self) -> str:
        return "".join(block.text for block in self.content)


class DeveloperMessage(StrictModel):
    role: Literal["developer"] = "developer"
    content: list[TextBlock] = Field(default_factory=list)

    @property
    def text(self) -> str:
        return "".join(block.text for block in self.content)


class UserMessage(StrictModel):
    role: Literal["user"] = "user"
    content: list[TextBlock | ImageBlock] = Field(default_factory=list)
    # 程序说明（A01）：随附件自动生成的路径/读取指引等包装文本，独立保存，**不进
    # content**——用户原话因此全程纯净（约束抽取、回查、展示都只看 content/text）。
    # 出口渲染（openai_compat._user_content）在发请求前把它作为独立 text part 注入。
    # 旧日志没有该字段：加载时用默认空串，行为与从前逐字一致。
    program_note: str = ""

    @property
    def text(self) -> str:
        return "".join(block.text for block in self.content if isinstance(block, TextBlock))


class AssistantMessage(StrictModel):
    role: Literal["assistant"] = "assistant"
    content: list[TextBlock | ReasoningBlock | ToolCallBlock] = Field(default_factory=list)
    # 流被中断时仍要落盘的半截消息：否则模型下一轮会以为自己没说过话。
    interrupted: bool = False
    finish: FinishReason | None = None

    @property
    def text(self) -> str:
        return "".join(block.text for block in self.content if isinstance(block, TextBlock))

    @property
    def tool_calls(self) -> list[ToolCallBlock]:
        return [block for block in self.content if isinstance(block, ToolCallBlock)]


class ToolResultMessage(StrictModel):
    """工具结果。

    `content` 允许带 `ImageBlock`（给模型看的截图）和 `WidgetBlock`（只给人看的图表）。
    手机世界的一次 observe 常常"文字说不清，一张图就清楚"（自绘界面、WebView、
    视频、纯图标网格）。但 **OpenAI 协议的 `tool` 角色只接受字符串**，图片不能塞在
    tool 消息里——所以适配器会把它拆成 `tool(文本)` 紧跟一条 `user(文本 + 图)`
    两条消息（见 `openai_compat`）。`WidgetBlock` 更干脆：只走 UI，不发 provider。
    拆分与过滤都发生在序列化层，消息模型只描述"这次工具返回了什么"。
    """

    role: Literal["tool"] = "tool"
    tool_call_id: str
    content: list[TextBlock | ImageBlock | WidgetBlock] = Field(default_factory=list)
    is_error: bool = False

    @property
    def text(self) -> str:
        return "".join(block.text for block in self.content if isinstance(block, TextBlock))

    @property
    def images(self) -> list[ImageBlock]:
        return [block for block in self.content if isinstance(block, ImageBlock)]

    @property
    def widgets(self) -> list[WidgetBlock]:
        return [block for block in self.content if isinstance(block, WidgetBlock)]


type Message = Annotated[
    SystemMessage | DeveloperMessage | UserMessage | AssistantMessage | ToolResultMessage,
    Field(discriminator="role"),
]


# —————————————————————————— 流 ——————————————————————————


class LlmErrorInfo(StrictModel):
    """可序列化的错误快照，用于 `finish` chunk 与 `turn/end{error}`。"""

    code: str
    message: str


class BlockStart(StrictModel):
    type: Literal["block-start"] = "block-start"
    index: int
    kind: Literal["text", "reasoning", "tool_call"]


class TextDelta(StrictModel):
    type: Literal["text-delta"] = "text-delta"
    index: int
    text: str


class ReasoningDelta(StrictModel):
    type: Literal["reasoning-delta"] = "reasoning-delta"
    index: int
    text: str


class ToolCallDelta(StrictModel):
    """工具调用增量。

    `arguments_delta` 是**字符串片段**，不是 JSON 对象——provider 会把它切片流式下发，
    拼装完成前任何一次解析都可能失败。折叠器负责拼装。
    """

    type: Literal["tool-call-delta"] = "tool-call-delta"
    index: int
    id: str | None = None
    name: str | None = None
    arguments_delta: str = ""


class BlockEnd(StrictModel):
    type: Literal["block-end"] = "block-end"
    index: int


class UsageChunk(StrictModel):
    type: Literal["usage"] = "usage"
    usage: Usage


class FinishChunk(StrictModel):
    type: Literal["finish"] = "finish"
    reason: FinishReason
    error: LlmErrorInfo | None = None


type StreamChunk = Annotated[
    BlockStart | TextDelta | ReasoningDelta | ToolCallDelta | BlockEnd | UsageChunk | FinishChunk,
    Field(discriminator="type"),
]


# —————————————————————————— 工具 schema 与请求 ——————————————————————————


class ToolSchema(StrictModel):
    """发给 provider 的工具描述。由 `tools` 层从 `ToolDefinition` 转换而来。"""

    name: str
    description: str
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})


class LlmTraceSection(StrictModel):
    """已注入的一段上下文的来源与规模。由 Context Builder 的真实分节投影而来。"""

    key: str
    title: str = ""
    body: str = ""
    category: str = ""
    chars: int = 0
    priority: int = 0


class LlmTraceContext(StrictModel):
    """一次最终发往 Provider 的请求的可归因身份。

    这里只放**事实标识**，不放诊断回调或不可序列化对象：追踪层失败不能被回调拖垮，
    也不能把诊断记录重新注入模型上下文。
    """

    request_id: str
    session_id: str | None = None
    turn_id: int | None = None
    step_id: int | None = None
    task_id: str | None = None
    agent_role: str = "primary"
    parent_session_id: str | None = None
    source: str = "agent_loop"
    provider: str = ""
    attempt: int = 1
    retry_group: str | None = None
    # TASK-06：观测辅助（纯事实，不进模型上下文）。本轮之前累计的工具发现请求数，
    # 用于衡量"工具发现额外请求次数"；区分并发重叠由 started_ts/duration_ms 计算。
    discovery_queries: int = 0
    sections: tuple[LlmTraceSection, ...] = ()
    # 运行内回调，不落盘、不进消息：由 Agent Loop 注入，用来把请求摘要推给现有 SSE 总线。
    notify: Any = Field(default=None, exclude=True)


def new_llm_request_id() -> str:
    """每次实际 HTTP 请求一个新 id；Provider 重试不会复用。"""
    return f"llmreq_{uuid.uuid4().hex}"


class LlmRequest(StrictModel):
    model: str
    messages: list[Message] = Field(default_factory=list)
    tools: list[ToolSchema] = Field(default_factory=list)
    temperature: float | None = None
    max_tokens: int | None = None
    tool_choice: Literal["auto", "none", "required"] | None = None
    # 某些网关要求会话黏性路由头（本项目 .env 里的 UA_LLM_SESSION_HEADER 就是）。
    # 放在请求上而不是配置上：它是每会话的值，不是每 provider 的值。
    session_id: str | None = None
    # 可选追踪身份。它随请求一起走到最终发送点，确保记录的是**实际发送**的那一份。
    trace_context: LlmTraceContext | None = None


# —————————————————————————— 便捷构造 ——————————————————————————


def text_message(text: str) -> TextBlock:
    return TextBlock(text=text)


def user_text(text: str) -> UserMessage:
    return UserMessage(content=[TextBlock(text=text)])


def assistant_text(text: str) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)])


def tool_result(tool_call_id: str, text: str, *, is_error: bool = False) -> ToolResultMessage:
    return ToolResultMessage(
        tool_call_id=tool_call_id, content=[TextBlock(text=text)], is_error=is_error
    )


def message_text(message: Message) -> str:
    """取消息的可读文本，用于日志与 CLI 渲染（不用于请求构造）。"""
    return message.text
