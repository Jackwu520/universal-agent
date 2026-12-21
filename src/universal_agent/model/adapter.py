"""Provider 适配器契约。

**唯一方法 `stream()`**，且必须是异步生成器：同步返回 list 就等于放弃首字延迟。
`cancel` 是可选的——传进来就必须在每个可阻塞点上检查，否则用户按停止要等到下一个 token 才生效。

C5（D11）：本层额外提供 `LlmConcurrency` + `ConcurrencyLimitedAdapter`，在公共适配层
给 `stream()` 套一个 Runtime 级共享额度。只在「发起请求到流完成/关闭」期间占槽；
等待工具/审批/子代理/重试退避都不在 `stream()` 内，天然不占槽。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from typing import Any, Protocol, runtime_checkable

from universal_agent.kernel.cancel import CancelToken
from universal_agent.model.types import (
    LlmRequest,
    StreamChunk,
)


@runtime_checkable
class LlmAdapter(Protocol):
    name: str

    def stream(
        self, request: LlmRequest, *, cancel: CancelToken | None = None
    ) -> AsyncIterator[StreamChunk]:
        """流式请求。实现方负责：HTTP 生命周期、SSE 解析、错误分类、取消检查。"""
        ...


class LlmConcurrency:
    """Runtime 级共享的模型请求额度（D11 / `UA_LLM_MAX_PARALLEL`）。

    - `max_parallel <= 0`：不设闸门，走零开销直通分支（等价于空上下文管理器）。
    - `max_parallel > 0`：同一时刻最多这么多个真实在途 `stream()`；排队者等前面的
      流完成/关闭才拿到槽。超时、取消、异常、提前关闭都在 `finally` 里立即释放。
    - 统计是累计的轻量计数（`snapshot()`），只供诊断，不改变任何公开返回类型。
    """

    def __init__(self, max_parallel: int | None = 0) -> None:
        self.max_parallel = max(0, int(max_parallel or 0))
        self._semaphore: asyncio.Semaphore | None = None
        # 累计诊断计数；`running`/`queued` 为当前瞬时值。
        self.total_requests = 0
        self.total_queued_s = 0.0
        self.total_inflight_s = 0.0
        self.max_queued_s = 0.0
        self.running = 0
        self.queued = 0

    @property
    def limited(self) -> bool:
        return self.max_parallel > 0

    def set_max_parallel(self, value: int | None) -> None:
        """装配期调整上限；改上限会重建信号量，调用方须保证此刻无在途请求。"""
        limit = max(0, int(value or 0))
        if limit != self.max_parallel:
            self.max_parallel = limit
            self._semaphore = None

    def _semaphore_for_use(self) -> asyncio.Semaphore:
        # 延迟创建：Python 3.10+ 的 Semaphore 不绑定 loop，但装配期可能还没进 loop。
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.max_parallel)
        return self._semaphore

    async def acquire(self) -> float:
        """排队取槽；返回拿到槽的单调时刻，供 `release()` 计在途耗时。"""
        started = time.monotonic()
        self.total_requests += 1
        self.queued += 1
        try:
            await self._semaphore_for_use().acquire()
        except BaseException:
            self.queued -= 1
            raise
        granted = time.monotonic()
        self.queued -= 1
        self.running += 1
        waited = granted - started
        self.total_queued_s += waited
        if waited > self.max_queued_s:
            self.max_queued_s = waited
        return granted

    def release(self, granted: float) -> None:
        self.running -= 1
        self.total_inflight_s += time.monotonic() - granted
        self._semaphore_for_use().release()

    def snapshot(self) -> dict[str, int | float]:
        return {
            "max_parallel": self.max_parallel,
            "running": self.running,
            "queued": self.queued,
            "total_requests": self.total_requests,
            "total_queued_s": round(self.total_queued_s, 4),
            "total_inflight_s": round(self.total_inflight_s, 4),
            "max_queued_s": round(self.max_queued_s, 4),
        }


class ConcurrencyLimitedAdapter(LlmAdapter):
    """把共享额度套在真实适配器的 `stream()` 外；属性透传保持行为等价。

    不改动 `LlmAdapter.stream()` 的公开签名；`name` / `_trace_store` / `aclose` 等
    属性一律透传给内部适配器，registry 的旁路追踪等既有接线无需感知这层包装。
    """

    def __init__(self, inner: LlmAdapter, limiter: LlmConcurrency) -> None:
        self._inner = inner
        self._limiter = limiter

    @property
    def name(self) -> str:
        return self._inner.name

    @name.setter
    def name(self, value: str) -> None:
        # 基类 Protocol 把 name 声明为可写属性；透传写入保持包装等价。
        self._inner.name = value

    def __getattr__(self, item: str) -> Any:
        return getattr(self._inner, item)

    async def stream(
        self, request: LlmRequest, *, cancel: CancelToken | None = None
    ) -> AsyncIterator[StreamChunk]:
        limiter = self._limiter
        if not limiter.limited:
            # 0 = 不限制：直通分支，连计时都不做（与接线前逐字等价）。
            async for chunk in self._inner.stream(request, cancel=cancel):
                yield chunk
            return
        granted = await limiter.acquire()
        inner = self._inner.stream(request, cancel=cancel)
        try:
            async for chunk in inner:
                yield chunk
        finally:
            # 正常结束 / 提前关闭 / 取消 / 超时 / 异常都在这里立即放槽；
            # 同时收掉底层 HTTP 流，避免连接悬空（非生成器迭代器没有 aclose，跳过）。
            aclose = getattr(inner, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await aclose()
            limiter.release(granted)
