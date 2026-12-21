"""取消令牌测试：幂等、cause 不可覆盖、父子级联、可取消 sleep。"""

from __future__ import annotations

import pytest

from universal_agent.kernel.cancel import (
    CancelCause,
    Cancelled,
    CancelToken,
)


async def test_cancel_is_idempotent_and_keeps_first_cause() -> None:
    token = CancelToken()

    token.cancel(CancelCause.USER, reason="stop button")
    token.cancel(CancelCause.DISPOSED, reason="shutdown")

    assert token.cancelled
    assert token.cause is CancelCause.USER
    assert token.reason == "stop button"


async def test_raise_if_cancelled_carries_cause() -> None:
    token = CancelToken()
    token.cancel(CancelCause.HOOK, reason="policy")

    with pytest.raises(Cancelled) as excinfo:
        token.raise_if_cancelled()

    assert excinfo.value.cause is CancelCause.HOOK
    assert str(excinfo.value) == "cancelled:hook"


async def test_child_cancelled_by_parent_is_marked_parent() -> None:
    """子 agent 被父级取消时 cause 是 PARENT —— 这决定它不会在 UI 上被报成"用户取消"。"""
    parent = CancelToken()
    child = parent.child()

    parent.cancel(CancelCause.USER)

    assert child.cancelled
    assert child.cause is CancelCause.PARENT


async def test_child_created_after_parent_cancel_is_born_cancelled() -> None:
    parent = CancelToken()
    parent.cancel(CancelCause.DISPOSED)

    child = parent.child()

    assert child.cancelled
    assert child.cause is CancelCause.PARENT


async def test_wait_returns_when_cancelled() -> None:
    token = CancelToken()

    token.cancel(CancelCause.USER)
    await token.wait()  # 不应挂住

    assert token.cancelled


async def test_sleep_is_interruptible() -> None:
    token = CancelToken()
    token.cancel(CancelCause.USER)

    with pytest.raises(Cancelled):
        await token.sleep(10)
