"""流折叠：`AsyncIterator[StreamChunk]` → `AssistantMessage`。

这是"只有 stream()"的直接后果：完整消息不是 provider 给的，是我们折出来的。
所以折叠规则是**协议的一部分**，必须显式、可测，不能散在 agent loop 里。

三条容易写错的地方：

1. `usage` 出现在 `finish` 之后 → 协议违规。折叠器必须拒绝，否则成本上报会错位。
2. `max_tokens` 截断时可能留下一个参数没写完的 tool_call。**必须丢弃**——半个 JSON 不是工具调用，
   硬塞给 Tool Runtime 只会得到一条 `INVALID_ARGUMENTS`，白烧一次请求。
3. 中断/出错的流仍要产出 `AssistantMessage(interrupted=True)`，否则模型下一轮会以为自己没说过话。
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    BlockEnd,
    BlockStart,
    FinishChunk,
    FinishReason,
    LlmErrorInfo,
    ReasoningBlock,
    ReasoningDelta,
    StreamChunk,
    StrictModel,
    TextBlock,
    TextDelta,
    ToolCallBlock,
    ToolCallDelta,
    Usage,
    UsageChunk,
)
from universal_agent.agent.kernel.exceptions.errors import ErrorCode, LlmError

BlockKind = Literal["text", "reasoning", "tool_call"]


class FoldedStream(StrictModel):
    message: AssistantMessage
    usage: Usage | None = None
    finish: FinishReason = FinishReason.ERROR
    error: LlmErrorInfo | None = None


@dataclass(slots=True)
class _Builder:
    kind: BlockKind
    closed: bool = False
    text: list[str] = field(default_factory=list)
    call_id: str | None = None
    name: str | None = None
    arguments: list[str] = field(default_factory=list)


def fold_chunks(chunks: Iterable[StreamChunk]) -> FoldedStream:
    builders: dict[int, _Builder] = {}
    usage: Usage | None = None
    finish: FinishReason | None = None
    error: LlmErrorInfo | None = None

    for chunk in chunks:
        if finish is not None:
            # finish 之后只允许结束。usage 迟到等于账目错位，直接判协议违规。
            raise LlmError(
                f"chunk {chunk.type} received after finish",
                code=ErrorCode.LLM_BAD_RESPONSE,
                details={"after_finish": str(finish)},
            )

        if isinstance(chunk, BlockStart):
            if chunk.index in builders:
                raise LlmError(
                    f"duplicate block-start for index {chunk.index}",
                    code=ErrorCode.LLM_BAD_RESPONSE,
                )
            builders[chunk.index] = _Builder(kind=chunk.kind)
        elif isinstance(chunk, TextDelta):
            _builder_for(builders, chunk.index, "text").text.append(chunk.text)
        elif isinstance(chunk, ReasoningDelta):
            _builder_for(builders, chunk.index, "reasoning").text.append(chunk.text)
        elif isinstance(chunk, ToolCallDelta):
            builder = _builder_for(builders, chunk.index, "tool_call")
            # id 与 name 交错下发：后续 delta 常把其中一个带成空串 ""。空串不是 None，
            # 若用 `is not None` 会把首个 delta 已拿到的真 id 冲成 ""，丢失 tool_call_id
            # （审批/结果归位按它关联）。与 name 及 llm_trace 层一致：只在真值到达时覆盖。
            if chunk.id:
                builder.call_id = chunk.id
            # 工具名只在首个 delta 给全，后续 delta 常带空串 ""。空串不是 None，
            # 若用 `is not None` 会把已拿到的名字冲成 ""，导致 TOOL_NOT_FOUND。
            # 与 llm_trace 层保持一致：只在真值名字到达时覆盖。
            if chunk.name:
                builder.name = chunk.name
            builder.arguments.append(chunk.arguments_delta)
        elif isinstance(chunk, BlockEnd):
            if chunk.index in builders:
                builders[chunk.index].closed = True
        elif isinstance(chunk, UsageChunk):
            usage = chunk.usage
        elif isinstance(chunk, FinishChunk):
            finish = chunk.reason
            error = chunk.error
        else:  # pragma: no cover - 判别联合已穷举，这里只防未来新增类型忘了处理
            raise LlmError(
                f"unknown chunk: {type(chunk).__name__}", code=ErrorCode.LLM_BAD_RESPONSE
            )

    if finish is None:
        finish = FinishReason.ERROR
        error = LlmErrorInfo(
            code=str(ErrorCode.LLM_BAD_RESPONSE), message="stream ended without finish chunk"
        )

    content: list[TextBlock | ReasoningBlock | ToolCallBlock] = []
    for index in sorted(builders):
        builder = builders[index]
        if builder.kind == "text":
            content.append(TextBlock(text="".join(builder.text)))
        elif builder.kind == "reasoning":
            content.append(ReasoningBlock(text="".join(builder.text)))
        else:
            tool_call = _fold_tool_call(builder, finish)
            if tool_call is not None:
                content.append(tool_call)

    message = AssistantMessage(
        content=content,
        interrupted=finish in (FinishReason.ABORTED, FinishReason.ERROR),
        finish=finish,
    )
    return FoldedStream(message=message, usage=usage, finish=finish, error=error)


def _builder_for(builders: dict[int, _Builder], index: int, kind: BlockKind) -> _Builder:
    """容错：部分 provider 不发 block-start，直接在 delta 里给内容。缺就补一个。"""
    builder = builders.get(index)
    if builder is None:
        builder = _Builder(kind=kind)
        builders[index] = builder
        return builder
    if builder.kind != kind:
        raise LlmError(
            f"block {index} kind mismatch: {builder.kind} != {kind}",
            code=ErrorCode.LLM_BAD_RESPONSE,
        )
    return builder


def _fold_tool_call(builder: _Builder, finish: FinishReason) -> ToolCallBlock | None:
    if builder.name is None:
        # 只有 id 没有函数名：无法调度，丢弃。
        return None
    if not builder.closed and finish is not FinishReason.TOOL_CALLS:
        # 未闭合且不是工具轮结束：参数可能被截断（典型场景 max_tokens）。
        return None

    raw = "".join(builder.arguments).strip()
    arguments: dict[str, object] = {}
    arguments_error: str | None = None
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            arguments_error = f"invalid tool arguments JSON: {exc}"
        else:
            if isinstance(parsed, dict):
                arguments = parsed
            else:
                arguments_error = f"tool arguments must be an object, got {type(parsed).__name__}"

    return ToolCallBlock(
        id=builder.call_id or f"call_{builder.name}",
        name=builder.name,
        arguments=arguments,
        arguments_error=arguments_error,
    )
