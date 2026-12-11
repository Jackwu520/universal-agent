"""Kernel 事件总线测试。

断言的是**派发语义**，不是"能跑"：异常隔离、拦截链改写入参、取消不被吞。
"""

from __future__ import annotations

import pytest

from universal_agent.agent.kernel.events.bus import TypedEventBus
from universal_agent.agent.kernel.types.cancel import CancelCause, Cancelled, CancelToken


async def test_emit_delivers_in_subscription_order() -> None:
    bus = TypedEventBus()
    seen: list[str] = []

    async def first(_: object) -> None:
        seen.append("first")

    async def second(_: object) -> None:
        seen.append("second")

    bus.on("ping", first)
    bus.on("ping", second)

    await bus.emit("ping", None)

    assert seen == ["first", "second"]


async def test_emit_isolates_handler_failure() -> None:
    bus = TypedEventBus()
    seen: list[str] = []

    async def boom(_: object) -> None:
        raise RuntimeError("ui crashed")

    async def healthy(_: object) -> None:
        seen.append("ok")

    bus.on("event", boom)
    bus.on("event", healthy)

    await bus.emit("event", {"x": 1})  # 不抛

    assert seen == ["ok"]
    assert len(bus.failures) == 1
    assert bus.failures[0].event == "event"
    assert isinstance(bus.failures[0].error, RuntimeError)


async def test_serial_propagates_failure() -> None:
    bus = TypedEventBus()

    async def boom(_: object) -> None:
        raise RuntimeError("hook failed")

    bus.on("event", boom)

    with pytest.raises(RuntimeError, match="hook failed"):
        await bus.serial("event", None)


async def test_waterfall_allows_rewriting_payload() -> None:
    """拦截链的核心能力：工具调用在 dispatch 前被策略层加字段 / 改参数。"""
    bus = TypedEventBus()

    async def add_trace(payload: dict[str, object]) -> dict[str, object] | None:
        return {**payload, "trace": "abc"}

    async def noop(_: dict[str, object]) -> None:
        return None

    bus.on("tools/pre-execute", add_trace)
    bus.on("tools/pre-execute", noop)

    result = await bus.waterfall("tools/pre-execute", {"name": "read_file"})

    assert result == {"name": "read_file", "trace": "abc"}


async def test_waterfall_propagates_rejection() -> None:
    bus = TypedEventBus()

    async def reject(_: object) -> None:
        raise PermissionError("read-only mode")

    bus.on("agent/pre-step", reject)

    with pytest.raises(PermissionError):
        await bus.waterfall("agent/pre-step", {"step": 1})


async def test_unsubscribe_stops_delivery() -> None:
    bus = TypedEventBus()
    seen: list[int] = []

    async def handler(payload: int) -> None:
        seen.append(payload)

    off = bus.on("tick", handler)
    await bus.emit("tick", 1)
    off()
    await bus.emit("tick", 2)

    assert seen == [1]
    assert bus.listener_count("tick") == 0


async def test_on_any_receives_every_event() -> None:
    bus = TypedEventBus()
    seen: list[str] = []

    async def spy(payload: object) -> None:
        seen.append(str(payload))

    bus.on_any(spy)

    await bus.emit("a", "1")
    await bus.emit("b", "2")

    assert seen == ["1", "2"]


async def test_cancellation_is_not_swallowed_by_emit() -> None:
    """取消是 BaseException：广播路径不允许把它当普通监听器异常隔离掉。"""
    bus = TypedEventBus()
    token = CancelToken()

    async def cancel_midway(_: object) -> None:
        token.cancel(CancelCause.USER)
        token.raise_if_cancelled()

    bus.on("event", cancel_midway)

    with pytest.raises(Cancelled):
        await bus.emit("event", None)
    assert bus.failures == ()
