"""类型化事件总线。

为什么不用第三方 pub/sub：它们只有"广播"一种语义，表达不了**能改写入参的拦截链**
（`tools/pre-execute` 要给工具调用加字段、`agent/pre-step` 要让本步拒绝进入）。
`DECISIONS.md` D-003 已记录否决理由。

三档派发，语义**故意不同**：

| 档位 | 异常处理 | 用途 |
|---|---|---|
| `emit` | 隔离：单个监听者抛错不影响其他监听者，也不影响主流程 | UI 推送、日志、指标——"副本型"监听者 |
| `serial` | 不隔离：第一个异常向上抛 | 有语义的串行钩子——失败必须让调用方知道 |
| `waterfall` | 不隔离 | 决策链：每个 handler 可改写值，改坏了必须炸 |

`Cancelled` 是 `BaseException`，三档都不会吞它。这是刻意的。
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

Handler = Callable[[Any], Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class DispatchFailure:
    """`emit` 期间被隔离的监听者异常，供测试与可观测性断言。"""

    event: str
    handler: str
    error: BaseException


class TypedEventBus:
    def __init__(
        self,
        *,
        logger: logging.Logger | None = None,
        max_failures: int = 64,
    ) -> None:
        self._handlers: dict[str, list[Handler]] = {}
        self._any: list[Handler] = []
        self._failures: deque[DispatchFailure] = deque(maxlen=max_failures)
        self._logger = logger or logging.getLogger(__name__)

    # —— 订阅 ——

    def on(self, event: str, handler: Handler) -> Callable[[], None]:
        """订阅单个事件，返回取消订阅函数。

        返回 unsubscribe 而不是要求调用方持有引用：监听器泄漏是长驻进程最难查的问题之一。
        """
        bucket = self._handlers.setdefault(event, [])
        bucket.append(handler)

        def unsubscribe() -> None:
            current = self._handlers.get(event)
            if not current:
                return
            try:
                current.remove(handler)
            except ValueError:
                return
            if not current:
                self._handlers.pop(event, None)

        return unsubscribe

    def on_any(self, handler: Handler) -> Callable[[], None]:
        self._any.append(handler)

        def unsubscribe() -> None:
            try:
                self._any.remove(handler)
            except ValueError:
                return

        return unsubscribe

    # —— 派发 ——

    async def emit(self, event: str, payload: Any = None) -> None:
        for handler in self._snapshot(event):
            try:
                await handler(payload)
            except Exception as exc:
                self._record_failure(event, handler, exc)

    async def serial(self, event: str, payload: Any = None) -> None:
        for handler in self._snapshot(event):
            await handler(payload)

    async def waterfall(self, event: str, payload: Any = None, *, initial: Any = None) -> Any:
        """拦截链：每个 handler 收到当前值，返回非 None 即替换。

        没有中间件式的 `next()` 不是简化，而是把"能否短路"这件事变成显式返回值：
        想拒绝就让 handler 抛异常（携带决策原因），想改就让 handler 返回值。
        """
        value = payload if initial is None else initial
        for handler in self._snapshot(event):
            replacement = await handler(value)
            if replacement is not None:
                value = replacement
        return value

    def _snapshot(self, event: str) -> list[Handler]:
        # 拷贝：handler 内部可能订阅/退订，边遍历边改会漏派发。
        return [*self._handlers.get(event, ()), *self._any]

    def _record_failure(self, event: str, handler: Handler, exc: BaseException) -> None:
        name = getattr(handler, "__qualname__", repr(handler))
        self._failures.append(DispatchFailure(event=event, handler=name, error=exc))
        self._logger.exception("event handler failed: event=%s handler=%s", event, name)

    # —— 观测 ——

    @property
    def failures(self) -> tuple[DispatchFailure, ...]:
        return tuple(self._failures)

    def listener_count(self, event: str | None = None) -> int:
        if event is None:
            return sum(len(v) for v in self._handlers.values()) + len(self._any)
        return len(self._handlers.get(event, ())) + len(self._any)

    def clear(self) -> None:
        self._handlers.clear()
        self._any.clear()
