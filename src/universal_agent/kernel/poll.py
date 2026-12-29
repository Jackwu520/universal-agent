"""极小的常驻轮询循环助手。

只收口 `asyncio.Task` 启停与「tick → 可选维护 → clock_sleep」三段骨架；
业务 tick、异常日志、维护钩子与任务名全部由调用方注入，不承载任何领域语义。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from universal_agent.kernel.clock import Clock
from universal_agent.kernel.clock import sleep as clock_sleep

_LOGGER = logging.getLogger(__name__)


def start_poll(
    coro_factory: Callable[[], Coroutine[Any, Any, None]], *, task_name: str
) -> asyncio.Task[None]:
    """创建带明确任务名的后台轮询任务（由调用方管理幂等启停）。

    `asyncio.create_task` 只接受协程：工厂必须是 `async def` 调用（返回 Coroutine），
    不能是任意 `Awaitable`（Future 等），在类型上就钉住。
    """
    return asyncio.create_task(coro_factory(), name=task_name)


async def stop_poll(task: asyncio.Task[None] | None) -> None:
    """取消轮询任务并等待退出；`None` 时直接返回，可重复调用。"""
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def poll_loop(
    *,
    running: Callable[[], bool],
    tick: Callable[[], Awaitable[Any]],
    clock: Clock,
    interval_s: float,
    task_name: str,
    error_message: str | None = None,
    maintenance: Callable[[], Awaitable[None]] | None = None,
    maintenance_error_message: str | None = None,
) -> None:
    """按注入时钟反复执行 `tick`，隔离 tick/维护异常并保留各调用方日志文案。"""
    tick_error = error_message or f"{task_name} tick failed"
    maintenance_error = maintenance_error_message or f"{task_name} maintenance tick failed"
    while running():
        try:
            await tick()
        except Exception:
            _LOGGER.exception(tick_error)
        if maintenance is not None:
            try:
                await maintenance()
            except Exception:
                _LOGGER.exception(maintenance_error)
        await clock_sleep(clock, interval_s)


__all__ = [
    "poll_loop",
    "start_poll",
    "stop_poll",
]
