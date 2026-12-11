"""重试：只在"一个 chunk 都没发出去"时重试。

为什么不在中途重试：重试意味着**重新生成**，已经推给 UI 的 token 无法撤回，重来会产生重复文本。
所以中途中止只能上报 `finish{aborted/error}`，由 agent loop 决定是补一条 `assistant/message{interrupted}`
还是让用户重发。

重试必须**可观测**：每次重试都通过 `on_retry` 回调上报，由 runtime 写成 `llm/retry` 事件。
静默重试会让"为什么这次慢了 8 秒"永远查不出来。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from universal_agent.agent.intelligence.contracts.types import StreamChunk, StrictModel
from universal_agent.agent.kernel.exceptions.errors import AgentError
from universal_agent.agent.kernel.types.cancel import Cancelled, CancelToken


class RetryPolicy(StrictModel):
    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 8.0


@dataclass(frozen=True, slots=True)
class RetryRecord:
    attempt: int  # 即将进行的第几次尝试（1 表示第一次重试）
    delay: float
    code: str
    message: str


RetryHook = Callable[[RetryRecord], Awaitable[None]]


def is_retryable(exc: BaseException) -> bool:
    return isinstance(exc, AgentError) and exc.retryable


async def stream_with_retry(
    open_stream: Callable[[], AsyncIterator[StreamChunk]],
    policy: RetryPolicy,
    *,
    cancel: CancelToken | None = None,
    on_retry: RetryHook | None = None,
) -> AsyncIterator[StreamChunk]:
    attempt = 0
    while True:
        attempt += 1
        emitted = False
        try:
            async for chunk in open_stream():
                emitted = True
                yield chunk
            return
        except Cancelled:
            raise
        except Exception as exc:
            if emitted or not is_retryable(exc) or attempt >= policy.max_attempts:
                raise
            delay = min(policy.max_delay, policy.base_delay * (2 ** (attempt - 1)))
            if on_retry is not None:
                code = getattr(exc, "code", "UNKNOWN")
                await on_retry(
                    RetryRecord(attempt=attempt, delay=delay, code=str(code), message=str(exc))
                )
            if cancel is not None:
                await cancel.sleep(delay)
            else:
                await asyncio.sleep(delay)
