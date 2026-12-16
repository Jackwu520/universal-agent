"""Home World 的内存实现：不接硬件的设备表。

它只做一件事：**把 `HomeStore` 的六个动作映射到内存里的实体状态。**

刻意不在这里定义任何 capability —— 那些在 `caps.py`。这条边界是"换实现不改契约"的
唯一保证：将来 `mqtt.py` 只要也实现这六个方法，模型看到的工具、参数、描述一个字都不用变。

故障注入（`inject`）不是玩具：设备离线、命令发了没生效，是家居世界最常见的两种失败，
而它们恰好是"只看返回值"的实现在测试里永远遇不到的。没有它，`ActionStatus.UNREACHABLE`
与 `MISMATCH` 这两条分支就只是写在文档里的字符串。
"""

from __future__ import annotations

from universal_agent.extensions.capabilities.contracts.types import ActionStatus, ToolDefinition
from universal_agent.extensions.worlds.home.caps import build_home_tools
from universal_agent.extensions.worlds.home.model import (
    Entity,
    EntityState,
    EntityType,
    HomeError,
    HomeSnapshot,
)


def _device(
    entity_id: str,
    kind: EntityType,
    name: str,
    room: str,
    **state: object,
) -> Entity:
    return Entity(
        entity_id=entity_id,
        type=kind,
        name=name,
        metadata={"room": room},
        state=EntityState(**state),  # type: ignore[arg-type]
    )


class MockHomeStore:
    def __init__(self) -> None:
        self._entities: dict[str, Entity] = {
            # 客厅两盏灯：这是"房间不是设备身份"的最直接证明——
            # 旧模型里 lights 的 key 是房间，第二盏灯根本放不进去。
            "light.living_room_main": _device(
                "light.living_room_main",
                EntityType.LIGHT,
                "客厅主灯",
                "living_room",
                power="off",
                brightness=60,
            ),
            "light.living_room_strip": _device(
                "light.living_room_strip",
                EntityType.LIGHT,
                "客厅氛围灯",
                "living_room",
                power="off",
                brightness=30,
            ),
            "light.bedroom_main": _device(
                "light.bedroom_main",
                EntityType.LIGHT,
                "卧室主灯",
                "bedroom",
                power="off",
                brightness=40,
            ),
            "light.kitchen_main": _device(
                "light.kitchen_main",
                EntityType.LIGHT,
                "厨房灯",
                "kitchen",
                power="off",
                brightness=80,
            ),
            "lock.front_door": _device(
                "lock.front_door", EntityType.LOCK, "入户门", "entrance", locked=True
            ),
            "sensor.living_room_temperature": _device(
                "sensor.living_room_temperature",
                EntityType.SENSOR,
                "客厅温度",
                "living_room",
                temperature=22.0,
            ),
        }
        self._revision = 0
        # entity_id -> "offline" | "stuck"
        self._faults: dict[str, str] = {}

    # —— 测试 / 演示用 ——

    def inject(self, entity_id: str, fault: str | None) -> None:
        """给某个实体注入故障。`None` 表示恢复正常。"""
        if fault is None:
            self._faults.pop(entity_id, None)
        else:
            self._faults[entity_id] = fault

    def set_available(self, entity_id: str, available: bool) -> Entity:
        """设置实体是否可达（模拟真实世界里的设备离线/恢复状态变化）。"""
        entity = self._entities.get(entity_id)
        if entity is None:
            known = "、".join(sorted(self._entities))
            raise HomeError(ActionStatus.FAILED, f"未知实体 {entity_id}。可用的有：{known}")
        if entity.state.available == available:
            return entity
        entity.state.available = available
        self._revision += 1
        return entity

    def set_temperature(self, entity_id: str, temperature: float) -> Entity:
        """更新传感器温度读数（仅 SENSOR 实体；供事件生产演示/测试使用）。"""
        entity = self._entities.get(entity_id)
        if entity is None:
            known = "、".join(sorted(self._entities))
            raise HomeError(ActionStatus.FAILED, f"未知实体 {entity_id}。可用的有：{known}")
        if entity.type is not EntityType.SENSOR:
            raise HomeError(
                ActionStatus.FAILED,
                f"{entity.name}（{entity_id}）是 {entity.type}，不是传感器",
            )
        entity.state.temperature = float(temperature)
        self._revision += 1
        return entity

    # —— HomeStore ——

    def observe(self) -> HomeSnapshot:
        return HomeSnapshot(
            revision=self._revision,
            entities=[entity.model_copy(deep=True) for entity in self._entities.values()],
        )

    async def turn_on(self, target: str) -> Entity:
        entity = self._require(target, EntityType.LIGHT, "开灯")
        entity.state.power = "on"
        self._revision += 1
        return entity

    async def turn_off(self, target: str) -> Entity:
        entity = self._require(target, EntityType.LIGHT, "关灯")
        entity.state.power = "off"
        self._revision += 1
        return entity

    async def set_brightness(self, target: str, level: int) -> Entity:
        entity = self._require(target, EntityType.LIGHT, "调亮度")
        entity.state.brightness = level
        # 亮度 0 就是关灯；大于 0 就开灯。接口这么说，实现就必须这么做，
        # 否则会出现"亮度 0 但灯还亮着"——而用户看到的正是灯亮着。
        entity.state.power = "on" if level > 0 else "off"
        self._revision += 1
        return entity

    async def lock(self, target: str) -> Entity:
        entity = self._require(target, EntityType.LOCK, "上锁")
        entity.state.locked = True
        self._revision += 1
        return entity

    async def unlock(self, target: str) -> Entity:
        entity = self._require(target, EntityType.LOCK, "开锁")
        if self._faults.get(target) == "stuck":
            # 命令送达了、设备也回应了，但机械结构没动。返回**没有变化**的状态，
            # 由 capability 层的期望校验发现不一致——这正是 MISMATCH 要覆盖的场景。
            return entity
        entity.state.locked = False
        self._revision += 1
        return entity

    # —— 内部 ——

    def _require(self, target: str, expected: EntityType, action: str) -> Entity:
        """三道检查：存不存在、离不离线、类型对不对。

        顺序有讲究：先判断存在，否则"设备不存在"会被报成"设备离线"，
        而这两件事的修复方式完全不同（改 target vs 等设备上线）。
        """
        entity = self._entities.get(target)
        if entity is None:
            known = "、".join(sorted(self._entities))
            raise HomeError(
                ActionStatus.FAILED,
                f"未知实体 {target}。可用的有：{known}（也可以先调 home_observe）",
            )
        if self._faults.get(target) == "offline":
            raise HomeError(ActionStatus.UNREACHABLE, f"{entity.name} 离线，命令没有送达")
        if entity.type is not expected:
            raise HomeError(
                ActionStatus.FAILED,
                f"{entity.name}（{target}）是 {entity.type}，不能执行「{action}」",
            )
        return entity


def build_mock_home_tools() -> list[ToolDefinition]:
    """装配入口：一组挂在内存设备上的 capability。

    只返回 tools 而不是 (tools, store)：产品层只关心"装哪些工具"。
    需要拿到 store 注入故障的调用方（测试、演示脚本）自己 `MockHomeStore()`
    再 `build_home_tools(store)` 就行——那让"我操作的是哪一份状态"变成显式的。
    """
    return build_home_tools(MockHomeStore(), simulated=True)


__all__ = ["MockHomeStore", "build_mock_home_tools"]
