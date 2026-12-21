"""重试策略测试：只重试"还没吐出任何 chunk"的失败，且必须可观测。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.agent.intelligence.contracts.types import LlmRequest, StreamChunk, user_text
from universal_agent.agent.intelligence.routing.retry import (
    RetryPolicy,
    RetryRecord,
    stream_with_retry,
)
from universal_agent.kernel.errors import (
    ErrorCode,
    LlmError,
)
from universal_agent.kernel.cancel import (
    CancelCause,
    Cancelled,
    CancelToken,
)

REQUEST = LlmRequest(model="test", messages=[user_text("hi")])
POLICY = RetryPolicy(max_attempts=3, base_delay=0.01, max_delay=0.02)


def rate_limit() -> LlmError:
    return LlmError("slow down", code=ErrorCode.LLM_RATE_LIMITED, retryable=True)


async def collect(
    fake: FakeLlm,
    *,
    policy: RetryPolicy = POLICY,
    cancel: CancelToken | None = None,
    on_retry: Callable[[RetryRecord], Awaitable[None]] | None = None,
) -> list[StreamChunk]:
    return [
        chunk
        async for chunk in stream_with_retry(
            lambda: fake.stream(REQUEST, cancel=cancel), policy, cancel=cancel, on_retry=on_retry
        )
    ]


async def test_retries_before_first_chunk_then_succeeds() -> None:
    fake = FakeLlm([rate_limit(), text_stream("ok")])
    records: list[RetryRecord] = []

    async def on_retry(record: RetryRecord) -> None:
        records.append(record)

    chunks = await collect(fake, on_retry=on_retry)

    assert fake.calls == 2
    assert len(records) == 1
    assert records[0].code == str(ErrorCode.LLM_RATE_LIMITED)
    assert chunks[-1].type == "finish"


async def test_no_retry_after_first_chunk_was_emitted() -> None:
    """已经推给 UI 的 token 收不回来，重试会造成重复文本。"""
    chunks_with_failure = [*text_stream("partial")[:2], rate_limit()]
    fake = FakeLlm([chunks_with_failure])

    received: list[StreamChunk] = []
    with pytest.raises(LlmError):
        async for chunk in stream_with_retry(lambda: fake.stream(REQUEST), POLICY):
            received.append(chunk)

    assert fake.calls == 1
    assert received


async def test_gives_up_after_max_attempts() -> None:
    fake = FakeLlm([rate_limit(), rate_limit(), rate_limit()])
    records: list[RetryRecord] = []

    async def on_retry(record: RetryRecord) -> None:
        records.append(record)

    with pytest.raises(LlmError):
        await collect(fake, on_retry=on_retry)

    assert fake.calls == 3
    assert len(records) == 2
    assert [record.delay for record in records] == [0.01, 0.02]


async def test_non_retryable_error_is_not_retried() -> None:
    fake = FakeLlm([LlmError("bad key", code=ErrorCode.LLM_AUTH, retryable=False)])

    with pytest.raises(LlmError):
        await collect(fake)

    assert fake.calls == 1


async def test_cancel_during_backoff_stops_immediately() -> None:
    fake = FakeLlm([rate_limit(), text_stream("never")])
    token = CancelToken()
    records: list[RetryRecord] = []

    async def on_retry(record: RetryRecord) -> None:
        records.append(record)
        token.cancel(CancelCause.USER)

    with pytest.raises(Cancelled):
        async for _ in stream_with_retry(
            lambda: fake.stream(REQUEST),
            RetryPolicy(max_attempts=3, base_delay=5.0),
            cancel=token,
            on_retry=on_retry,
        ):
            pass

    assert fake.calls == 1
    assert len(records) == 1
