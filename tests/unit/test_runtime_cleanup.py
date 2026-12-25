"""Runtime 启动失败清理（UA-STABLE-02A / B2）的单元测试。

覆盖 `StartupCleanup` 的确定性语义：登记顺序的逆序释放、单步失败不阻断其余步骤、
重复调用幂等、所有权移交 Runtime 后不重复释放、提交成功后 disarm。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from universal_agent.bootstrap.lifecycle import LifecycleError, StartupCleanup


async def test_startup_cleanup_unwinds_in_reverse_order_and_survives_failures() -> None:
    events: list[str] = []
    cleanup = StartupCleanup()
    cleanup.track("sync", lambda: events.append("sync"))
    cleanup.track("broken", _raise_sync)
    cleanup.track("async", _record_async(events, "async"))

    await cleanup.aclose()
    await cleanup.aclose()  # 幂等：不会二次释放

    assert events == ["async", "sync"]


async def test_startup_cleanup_attach_transfers_ownership_without_double_close() -> None:
    events: list[str] = []
    cleanup = StartupCleanup()
    cleanup.track("early", lambda: events.append("early"))

    async def close_runtime() -> None:
        events.append("runtime-close")

    cleanup.attach(close_runtime)
    await cleanup.aclose()
    await cleanup.aclose()

    assert events == ["runtime-close"]


async def test_startup_cleanup_commit_disarms_pending_callbacks() -> None:
    events: list[str] = []
    cleanup = StartupCleanup()
    cleanup.track("early", lambda: events.append("early"))
    cleanup.commit()
    await cleanup.aclose()
    assert events == []


async def test_startup_cleanup_track_after_attach_is_rejected() -> None:
    cleanup = StartupCleanup()
    cleanup.attach(_noop_async)
    try:
        cleanup.track("late", lambda: None)
    except LifecycleError:
        return
    raise AssertionError("tracking after ownership transfer must be rejected")


def _raise_sync() -> None:
    raise RuntimeError("boom")


def _record_async(events: list[str], name: str) -> Callable[[], Awaitable[None]]:
    async def _run() -> None:
        await asyncio.sleep(0)
        events.append(name)

    return _run


async def _noop_async() -> None:
    return None
