"""Home World 事件桥接器：把世界状态变化发布成统一外部事件。

生产者建立在 Home World 既有接口上：只读 `HomeStore.observe()` 的快照，对比上次
基线，把真实的状态变化（设备离线/上线、传感器越过阈值）转成 `ExternalEvent` 交给
`EventPublisher`。它不直接写事件库，也不绕过校验——所有事件都走
`EventTriggerService.publish` 的统一契约。

**验证性质声明**：默认面向 `MockHomeStore`（内存模拟设备，`simulated = True`），
是可控的进程内生产者；它不监听真实硬件、MQTT broker 或 Home Assistant。本阶段用它
打通「事件生产 → 接入 → 规则匹配 → 持久化触发」闭环，不冒充真实设备验收。
真实设备事件监听器（MQTT / HA 推送）不在本阶段范围内。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from universal_agent.kernel.clock import (
    Clock,
    SystemClock,
)
from universal_agent.extensions.worlds.home.caps import HomeStore
from universal_agent.platform.events.contracts import (
    EventPublisher,
    ExternalEvent,
    PublishResult,
    new_event_id,
)


class HomeEventBridge:
    """Home World 的可控事件生产者（基于 `observe` 快照差分）。"""

    simulated = True

    def __init__(
        self,
        store: HomeStore,
        publisher: EventPublisher,
        *,
        source: str = "home.mock",
        scope: str = "local",
        clock: Clock | None = None,
        temperature_thresholds: Mapping[str, float] | None = None,
    ) -> None:
        self._store = store
        self._publisher = publisher
        self._source = source
        self._scope = scope
        self._clock = clock or SystemClock()
        self._thresholds = dict(temperature_thresholds or {})
        self._last: dict[str, tuple[bool, float | None]] = {}
        for entity in store.observe().entities:
            self._last[entity.entity_id] = (entity.state.available, entity.state.temperature)

    @property
    def source(self) -> str:
        return self._source

    @property
    def scope(self) -> str:
        return self._scope

    async def sync(self) -> list[PublishResult]:
        """对比当前快照与上次基线，发布发生变化的标准化事件。返回发布结果列表。"""
        now = self._clock.now()
        results: list[PublishResult] = []
        snapshot = self._store.observe()
        for entity in sorted(snapshot.entities, key=lambda item: item.entity_id):
            current_available = entity.state.available
            current_temperature = entity.state.temperature
            previous = self._last.get(entity.entity_id)
            if previous is None:
                self._last[entity.entity_id] = (current_available, current_temperature)
                continue
            prev_available, prev_temperature = previous
            pending: list[tuple[str, dict[str, Any]]] = []
            if prev_available and not current_available:
                pending.append(
                    (
                        "device.offline",
                        {
                            "entity_id": entity.entity_id,
                            "name": entity.name,
                            "available": False,
                        },
                    )
                )
            elif not prev_available and current_available:
                pending.append(
                    (
                        "device.online",
                        {
                            "entity_id": entity.entity_id,
                            "name": entity.name,
                            "available": True,
                        },
                    )
                )
            threshold = self._thresholds.get(entity.entity_id)
            if (
                threshold is not None
                and prev_temperature is not None
                and current_temperature is not None
                and current_temperature != prev_temperature
            ):
                direction: str | None = None
                if prev_temperature <= threshold < current_temperature:
                    direction = "above"
                elif prev_temperature >= threshold > current_temperature:
                    direction = "below"
                if direction is not None:
                    pending.append(
                        (
                            "sensor.threshold_changed",
                            {
                                "entity_id": entity.entity_id,
                                "name": entity.name,
                                "value": current_temperature,
                                "previous": prev_temperature,
                                "threshold": threshold,
                                "direction": direction,
                            },
                        )
                    )
            for event_type, payload in pending:
                event = ExternalEvent(
                    event_id=new_event_id(),
                    event_type=event_type,
                    source=self._source,
                    subject=entity.entity_id,
                    occurred_at=now,
                    received_at=now,
                    scope=self._scope,
                    payload=payload,
                )
                results.append(await self._publisher.publish(event))
            self._last[entity.entity_id] = (current_available, current_temperature)
        return results


__all__ = ["HomeEventBridge"]
