"""测试替身：脚本化的假 LLM。

所有上层测试（agent loop、tool pipeline、recovery）都跑在它上面，所以它的行为必须与真实
adapter **同构**：同样的 7 种 chunk、同样的 usage 先于 finish、同样的打断位置。
一个"太方便"的 fake 会让上层测试变成幻觉。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterable
from typing import Any

from universal_agent.agent.intelligence.contracts.types import (
    BlockEnd,
    BlockStart,
    FinishChunk,
    FinishReason,
    LlmRequest,
    StreamChunk,
    TextDelta,
    ToolCallDelta,
    Usage,
    UsageChunk,
)
from universal_agent.agent.kernel.types.cancel import CancelToken


def text_stream(
    text: str,
    *,
    chunk_size: int = 4,
    usage: Usage | None = None,
    finish: FinishReason = FinishReason.STOP,
    block_index: int = 1,
) -> list[StreamChunk]:
    """把一段文本切成多个 text-delta，模拟真实的分片节奏。"""
    chunks: list[StreamChunk] = [BlockStart(index=block_index, kind="text")]
    for start in range(0, len(text), chunk_size):
        chunks.append(TextDelta(index=block_index, text=text[start : start + chunk_size]))
    chunks.append(BlockEnd(index=block_index))
    if usage is not None:
        chunks.append(UsageChunk(usage=usage))
    chunks.append(FinishChunk(reason=finish))
    return chunks


def tool_stream(
    calls: Iterable[tuple[str, str, dict[str, Any]]],
    *,
    argument_chunk_size: int = 5,
    usage: Usage | None = None,
    close: bool = True,
) -> list[StreamChunk]:
    """calls: (call_id, name, arguments)。

    `close=False` 模拟 max_tokens 截断：参数没发完、没有 block-end。
    """
    chunks: list[StreamChunk] = []
    for offset, (call_id, name, arguments) in enumerate(calls):
        index = 2 + offset
        chunks.append(BlockStart(index=index, kind="tool_call"))
        chunks.append(ToolCallDelta(index=index, id=call_id, name=name))
        raw = json.dumps(arguments, ensure_ascii=False)
        for start in range(0, len(raw), argument_chunk_size):
            chunks.append(
                ToolCallDelta(index=index, arguments_delta=raw[start : start + argument_chunk_size])
            )
        if close:
            chunks.append(BlockEnd(index=index))
    if usage is not None:
        chunks.append(UsageChunk(usage=usage))
    chunks.append(FinishChunk(reason=FinishReason.TOOL_CALLS))
    return chunks


class FakeLlm:
    """按脚本逐次回放的假 adapter。

    脚本元素可以是 chunk 列表，也可以是异常（用于测试错误恢复）；元素用完后再调用会抛错，
    这样"agent 多调了一次 LLM"能被立刻发现，而不是静默返回空回复。
    """

    name = "fake"

    def __init__(
        self,
        script: Iterable[list[StreamChunk | BaseException] | BaseException],
        *,
        delay: float = 0.0,
    ) -> None:
        self._script: list[list[StreamChunk | BaseException] | BaseException] = list(script)
        self._delay = delay
        self.requests: list[LlmRequest] = []

    @property
    def calls(self) -> int:
        return len(self.requests)

    def stream(
        self, request: LlmRequest, *, cancel: CancelToken | None = None
    ) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        if not self._script:
            raise AssertionError("FakeLlm script exhausted: agent made an unexpected LLM call")
        step = self._script.pop(0)

        async def generator() -> AsyncIterator[StreamChunk]:
            if isinstance(step, BaseException):
                raise step
            for chunk in step:
                if isinstance(chunk, BaseException):
                    # 模拟"流到一半断掉"：脚本里的异常对象表示此处抛出。
                    raise chunk
                if cancel is not None:
                    cancel.raise_if_cancelled()
                    if self._delay:
                        await cancel.sleep(self._delay)
                elif self._delay:
                    await asyncio.sleep(self._delay)
                yield chunk
            if cancel is not None:
                cancel.raise_if_cancelled()

        return generator()
