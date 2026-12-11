"""请求级**总时限**：`RetryPolicy.request_timeout_s`。

守四件事，按重要性排序：

1. **卡住的流必须被掐断。** `httpx.Timeout` 只管"单次读写多久没动静"，一个持续吐
   chunk、永不结束的流可以无限期挂着——G10 的挂死就是这么来的。这里钉住"到点就抛"。
2. **默认关闭。** `request_timeout_s=None` 时一个计时分支都不进，行为与引入前逐字相同。
3. **既有重试语义不变。** 已经吐过 chunk 就不许重试（重试 = 重新生成，UI 会看到重复
   文本）；没吐过则可以重试，而且**每次 attempt 各自计时**。
4. **取消优先。** `Cancelled` 是 `BaseException`，绝不能在这个模块里被洗成
   `LLM_TIMEOUT`——用户按了停止，日志却写着"网关卡了"，归因就废了。

时限用的是 `asyncio.wait_for`（只 cancel 它自己包出来的那个 task），不是
`asyncio.timeout()`：后者会 cancel **整个任务**，把自定义 `Cancelled` 与
`CancelledError` 混在一起，还会绕过上层 `step_end` 的配对。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator

import pytest

from universal_agent.agent.intelligence.contracts.types import (
    FinishChunk,
    FinishReason,
    StreamChunk,
    TextDelta,
)
from universal_agent.agent.intelligence.routing.retry import (
    RetryPolicy,
    stream_with_retry,
)
from universal_agent.agent.kernel.exceptions.errors import AgentError, ErrorCode
from universal_agent.agent.kernel.types.cancel import CancelCause, Cancelled, CancelToken


def _no_backoff(max_attempts: int = 1, *, timeout_s: float | None) -> RetryPolicy:
    return RetryPolicy(
        max_attempts=max_attempts, base_delay=0.0, max_delay=0.0, request_timeout_s=timeout_s
    )


def _routine() -> AsyncIterator[StreamChunk]:
    """一条正常的短流（两个 delta + finish）。"""

    async def run() -> AsyncIterator[StreamChunk]:
        yield TextDelta(index=1, text="你")
        yield TextDelta(index=1, text="好")
        yield FinishChunk(reason=FinishReason.STOP)

    return run()


def _endless() -> AsyncIterator[StreamChunk]:
    """永不结束、但一直有 chunk 的流：`httpx.Timeout` 对它是瞎的。"""

    async def run() -> AsyncIterator[StreamChunk]:
        while True:
            yield TextDelta(index=1, text="x")
            await asyncio.sleep(0.01)

    return run()


def _stall() -> AsyncIterator[StreamChunk]:
    """一个 chunk 都不给，直接挂住（网关不返回时的形状）。"""

    async def run() -> AsyncIterator[StreamChunk]:
        await asyncio.sleep(30)
        yield FinishChunk(reason=FinishReason.STOP)

    return run()


def _one_then_stall() -> AsyncIterator[StreamChunk]:
    """吐过一个 chunk 之后挂住：已推给 UI 的内容收不回来，因此不许重试。"""

    async def run() -> AsyncIterator[StreamChunk]:
        yield TextDelta(index=1, text="半截")
        await asyncio.sleep(30)
        yield FinishChunk(reason=FinishReason.STOP)

    return run()


async def _drain(
    open_stream, policy: RetryPolicy, *, cancel: CancelToken | None = None
) -> list[StreamChunk]:
    return [
        chunk
        async for chunk in stream_with_retry(open_stream, policy, cancel=cancel)
    ]


# 测试级上限，比所有被测时限（0.05–5s）高一个层次：被测 0.05s、这里 3s。
# 加它的唯一目的是**让挂死变成可失败**。若总时限逻辑被移除（变异 M5），
# `_endless` / `_stall` / `_one_then_stall` 会永远不结束，用例就会挂在那里等
# CI 的 shell 超时——那是一次"卡住"，不是一次"报错"。有了这一层，同样的回归
# 会在 3 秒内变成 `TimeoutError`，立刻红，而不是把流水线吊死。
_TEST_CEILING_S = 3.0


# —— 1. 默认关闭 ——


async def test_default_policy_has_no_total_timeout() -> None:
    """默认 `None`：字段为 None，且正常的流照旧跑完（不进任何计时分支）。"""
    assert RetryPolicy().request_timeout_s is None

    started = time.monotonic()
    chunks = await _drain(_routine, RetryPolicy(max_attempts=1))
    elapsed = time.monotonic() - started

    assert chunks[-1].type == "finish"
    assert elapsed < 0.5


# —— 2. 卡住的流必须被掐断（T4）——


async def test_endless_stream_is_cut_off_by_the_total_timeout() -> None:
    """无限吐 chunk 的流也不能活过 `request_timeout_s`。"""
    started = time.monotonic()
    async with asyncio.timeout(_TEST_CEILING_S):
        with pytest.raises(AgentError) as caught:
            await _drain(_endless, _no_backoff(timeout_s=0.2))
    elapsed = time.monotonic() - started

    assert caught.value.code is ErrorCode.LLM_TIMEOUT
    # 复用已有错误码：这是"请求超时"，不是"这一轮干的活太多"。
    assert caught.value.retryable is True
    assert 0.2 <= elapsed < 2.0, f"时限 0.2s，实际用了 {elapsed:.2f}s"


async def test_stalled_stream_without_any_chunk_is_cut_off() -> None:
    """一个 chunk 都不给（网关不返回）：同样是到点就抛，不挂死。"""
    started = time.monotonic()
    async with asyncio.timeout(_TEST_CEILING_S):
        with pytest.raises(AgentError) as caught:
            await _drain(_stall, _no_backoff(timeout_s=0.1))

    assert caught.value.code is ErrorCode.LLM_TIMEOUT
    assert time.monotonic() - started < 2.0


# —— 3. 既有重试语义不变（T5）——


async def test_stream_that_already_emitted_is_not_retried() -> None:
    """吐过 chunk 之后超时：直接抛，`max_attempts` 一次都不消耗。"""
    opened: list[int] = []

    def opener() -> AsyncIterator[StreamChunk]:
        opened.append(1)
        return _one_then_stall()

    async with asyncio.timeout(_TEST_CEILING_S):
        with pytest.raises(AgentError) as caught:
            await _drain(opener, _no_backoff(max_attempts=3, timeout_s=0.1))

    assert caught.value.code is ErrorCode.LLM_TIMEOUT
    assert len(opened) == 1, "已经推给 UI 的 token 收不回来，重试会产生重复文本"


async def test_timeout_before_any_chunk_is_retried_with_a_fresh_deadline() -> None:
    """没吐过 chunk 的超时可以重试，且第二次重新计时（不是接着用剩下的额度）。"""
    opened: list[int] = []

    def opener() -> AsyncIterator[StreamChunk]:
        opened.append(1)
        return _stall()

    async with asyncio.timeout(_TEST_CEILING_S):
        with pytest.raises(AgentError) as caught:
            await _drain(opener, _no_backoff(max_attempts=2, timeout_s=0.1))

    assert caught.value.code is ErrorCode.LLM_TIMEOUT
    assert len(opened) == 2


# —— 4. 取消优先 ——


async def test_cancelled_stream_is_not_reported_as_a_timeout() -> None:
    """流里抛出的 `Cancelled` 必须原样上抛，不能被时限逻辑改写成 `LLM_TIMEOUT`。"""
    token = CancelToken(cause=CancelCause.USER)

    def opener() -> AsyncIterator[StreamChunk]:
        async def run() -> AsyncIterator[StreamChunk]:
            token.raise_if_cancelled()
            await asyncio.sleep(30)
            yield FinishChunk(reason=FinishReason.STOP)

        return run()

    # 不加测试级上限：这条走的不是时限路径（令牌已预置为取消，`raise_if_cancelled`
    # 立刻抛），没有"等一个永不结束的流"的分支，因此不会在 M5 下挂死。
    with pytest.raises(Cancelled):
        await _drain(opener, _no_backoff(timeout_s=5.0), cancel=token)


async def test_cancel_that_arrived_with_the_deadline_wins() -> None:
    """时限到的**那一刻**已经被取消：结果是取消，不是超时。

    取消是用户意志，压过任何时限（`DEC-003 §4.3`）。这条分支的具体形状是：
    流挂住了、用户在此期间按了停止、时钟随后才走到截止点。
    """
    token = CancelToken()

    def opener() -> AsyncIterator[StreamChunk]:
        async def run() -> AsyncIterator[StreamChunk]:
            token.cancel(CancelCause.USER)  # 先写 cause，再挂住
            await asyncio.sleep(30)
            yield FinishChunk(reason=FinishReason.STOP)

        return run()

    async with asyncio.timeout(_TEST_CEILING_S):
        with pytest.raises(Cancelled):
            await _drain(opener, _no_backoff(timeout_s=0.05), cancel=token)
