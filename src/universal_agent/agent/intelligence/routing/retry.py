"""重试：只在"一个 chunk 都没发出去"时重试。

为什么不在中途重试：重试意味着**重新生成**，已经推给 UI 的 token 无法撤回，重来会产生重复文本。
所以中途中止只能上报 `finish{aborted/error}`，由 agent loop 决定是补一条 `assistant/message{interrupted}`
还是让用户重发。

重试必须**可观测**：每次重试都通过 `on_retry` 回调上报，由 runtime 写成 `llm/retry` 事件。
静默重试会让"为什么这次慢了 8 秒"永远查不出来。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from universal_agent.agent.intelligence.contracts.types import StreamChunk, StrictModel
from universal_agent.agent.kernel.exceptions.errors import AgentError, ErrorCode
from universal_agent.agent.kernel.types.cancel import Cancelled, CancelToken


class RetryPolicy(StrictModel):
    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 8.0
    # 单次流的**总时长**上限（秒），从 attempt 开始到流结束，不是每个 chunk。
    # `None`（默认）= 不限：不进任何计时分支，行为与引入本字段前逐字一致。
    # 它与 provider 侧的 `httpx.Timeout` 不是一回事：那个管"单次读写多久没动静"，
    # 一个持续吐字节、永不结束的流可以无限期挂着——这里管的是整条流的总账。
    request_timeout_s: float | None = None


class _StreamTimedOut(Exception):
    """总时长到了。内部信号，绝不会逃出本模块（对外一律是 `LLM_TIMEOUT`）。"""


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
    on_attempt: Callable[[int], Awaitable[None]] | None = None,
) -> AsyncIterator[StreamChunk]:
    attempt = 0
    while True:
        attempt += 1
        # 每次真正的 HTTP 请求前通知一次；追踪用它把重试拆成独立 request_id。
        if on_attempt is not None:
            try:
                await on_attempt(attempt)
            except Exception:
                pass
        emitted = False
        # 每次 attempt 一个**独立的**截止时刻：重试意味着重开一条流，
        # 而不是继续花掉上一条流剩下的额度。
        deadline = _deadline(policy.request_timeout_s)
        failure: BaseException
        try:
            stream = open_stream()
            if deadline is None:
                # 默认路径：与引入总时限之前逐字相同的 `async for`，零额外对象、零计时。
                async for chunk in stream:
                    emitted = True
                    yield chunk
                return
            while True:
                item = await _next_before(stream, deadline)
                if item is None:
                    return
                emitted = True
                yield item
        except Cancelled:
            raise
        except _StreamTimedOut:
            # 取消优先：同一刻既到时限又已被取消时，用户意志压过时限。
            # 不先看这一眼，`turn/end` 会写 `error{LLM_TIMEOUT}`，而实际上是用户按了停止。
            if cancel is not None:
                cancel.raise_if_cancelled()
            # 复用已有错误码：这是"请求超时"，不是"这一轮干的活太多"（DEC-003）。
            # `retryable=True` 只在**一个 chunk 都没发出去**时才有意义——下面的闸门
            # 与其它失败走同一条规则；已经推给 UI 的内容重新生成只会变成重复文本。
            failure = AgentError(
                f"llm stream exceeded {policy.request_timeout_s}s",
                code=ErrorCode.LLM_TIMEOUT,
                retryable=True,
            )
        except Exception as exc:
            failure = exc

        if emitted or not is_retryable(failure) or attempt >= policy.max_attempts:
            raise failure
        delay = min(policy.max_delay, policy.base_delay * (2 ** (attempt - 1)))
        if on_retry is not None:
            code = getattr(failure, "code", "UNKNOWN")
            await on_retry(
                RetryRecord(attempt=attempt, delay=delay, code=str(code), message=str(failure))
            )
        if cancel is not None:
            await cancel.sleep(delay)
        else:
            await asyncio.sleep(delay)


def _deadline(timeout_s: float | None) -> float | None:
    """`None` = 关闭。**只看 `is None`**，不看真值：把 0 当"关闭"会让
    「配了 0」与「没配」变成同一件事，而 0 在语义上是"立刻超时"。
    `Settings` 已经把 `<= 0` 归成 `None`，这里不必再猜一遍。"""
    return None if timeout_s is None else time.monotonic() + timeout_s


async def _next_before(stream: AsyncIterator[StreamChunk], deadline: float) -> StreamChunk | None:
    """取下一个 chunk，但不超过截止时刻。`None` = 流已正常结束。

    为什么要一个 `wait_for` 而不是"取完再看表"：网关卡住时**根本没有下一个 chunk**，
    "取完再查"会永远等在那个 `__anext__` 上——那正是 G10 要解决的挂死。
    `wait_for` 只 cancel 它自己包出来的那个 task，不会把外层任务一起取消，
    因此不会绕过 `step_end` 配对，也不会把自定义 `Cancelled` 洗成 `TimeoutError`。
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _StreamTimedOut

    async def one() -> StreamChunk | None:
        # 把 `StopAsyncIteration`（正常结束）收敛成 `None`：不赌 CPython 让
        # `StopAsyncIteration` 穿过 `wait_for` 的那层协程时的行为。
        try:
            return await stream.__anext__()
        except StopAsyncIteration:
            return None

    try:
        return await asyncio.wait_for(one(), timeout=remaining)
    except TimeoutError:
        # 区分"我们的时限"与"流自己抛的 TimeoutError"：只有真过了截止时刻才算超时。
        # 否则一个内部超时会被记成 `LLM_TIMEOUT` + `retryable=True`，白白多打一次。
        if time.monotonic() < deadline:
            raise
        raise _StreamTimedOut from None
