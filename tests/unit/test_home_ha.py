"""Home Assistant 适配层的测试：映射、轮询、以及"离线不等于关着"。

这一组不起 HA 实例，用注入的 transport 模拟 `/api/states` 与 `/api/services/*`。
理由：这里要验的是**映射与轮询语义**，不是 HA 本身；真实链路的验证在
`tests/test_home_ha_live.py`（需要本地实例，缺了就跳过）。
"""

from __future__ import annotations

from typing import Any

import pytest

from universal_agent.agent.intelligence.contracts.types import ToolCallBlock
from universal_agent.extensions.capabilities.contracts.types import (
    ActionStatus,
    ToolContext,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.extensions.worlds.home.caps import build_home_tools
from universal_agent.extensions.worlds.home.ha import HaHomeStore, HaRejected, HaUnavailable
from universal_agent.extensions.worlds.home.model import EntityType, HomeError
from universal_agent.security.policy.permission import PermissionMode, Policy

LIGHT = "light.living_room"
LOCK = "lock.front_door"
TEMP = "sensor.living_room_temperature"


def ha_state(
    entity_id: str,
    state: str,
    **attributes: Any,
) -> dict[str, Any]:
    return {
        "entity_id": entity_id,
        "state": state,
        "attributes": attributes,
        "last_changed": "2026-12-03T12:00:00+00:00",
        "last_updated": "2026-12-03T12:00:00+00:00",
    }


class FakeHa:
    """最小的 HA 行为模拟：一个状态表 + 服务调用后按脚本变化。"""

    def __init__(self, states: list[dict[str, Any]], *, transition: dict[str, Any] | None = None):
        self.states = {item["entity_id"]: item for item in states}
        self.transition = transition or {}
        self.calls: list[tuple[str, str, Any]] = []

    def __call__(self, method: str, path: str, payload: Any = None) -> Any:
        self.calls.append((method, path, payload))
        if method == "GET" and path == "/api/states":
            return list(self.states.values())
        if method == "POST" and path.startswith("/api/services/"):
            # 真实 HA 的 200 只代表"请求被接受"，状态要等下次读才看得到。
            for entity_id, state in self.transition.items():
                self.states[entity_id] = state
            return []
        raise AssertionError(f"unexpected request {method} {path}")

    @property
    def posts(self) -> list[tuple[str, str, Any]]:
        return [call for call in self.calls if call[0] == "POST"]


def store_with(states: list[dict[str, Any]], **kwargs: Any) -> tuple[HaHomeStore, FakeHa]:
    fake = FakeHa(states, **kwargs)
    return HaHomeStore("http://ha", "token", transport=fake), fake


def registry_for(store: HaHomeStore) -> ToolRegistry:
    registry = ToolRegistry()
    registry.extend(build_home_tools(store))
    return registry


async def run(registry: ToolRegistry, name: str, args: dict[str, Any]) -> ToolOutcome:
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW))
    result = await executor.run(
        ToolCallBlock(id=f"c_{name}", name=name, arguments=args),
        ToolContext(session_id="s", turn=1, step=1),
    )
    return result.outcome


# —— 映射 ——


def test_maps_light_and_scales_brightness() -> None:
    """HA 的亮度是 0-255，本项目是 0-100。换算只在适配层发生。"""
    store, _ = store_with(
        [ha_state(LIGHT, "on", friendly_name="客厅灯", brightness=128, area_id="living_room")]
    )
    entity = store.observe().find(LIGHT)

    assert entity is not None
    assert entity.type is EntityType.LIGHT
    assert entity.name == "客厅灯"
    assert entity.metadata["room"] == "living_room"
    assert entity.state.power == "on"
    assert entity.state.brightness == 50


def test_unavailable_is_not_off() -> None:
    """离线必须表达成 available=False，而不是 power=off。

    这是安全语义：门锁失联被读成"锁着"，Agent 就会告诉用户"门是锁好的"。
    """
    store, _ = store_with([ha_state(LIGHT, "unavailable")])
    entity = store.observe().find(LIGHT)

    assert entity is not None
    assert entity.state.available is False
    assert entity.state.power is None


def test_ignores_domains_it_cannot_express() -> None:
    """`switch` / `climate` 没有映射，宁可不出现在观察里，也不要给出错的状态。"""
    store, _ = store_with(
        [
            ha_state(LIGHT, "off"),
            ha_state("switch.kettle", "on"),
            ha_state("climate.ac", "cool"),
        ]
    )
    assert store.observe().ids() == [LIGHT]


def test_sensor_needs_temperature_device_class() -> None:
    store, _ = store_with(
        [
            ha_state(TEMP, "22.5", device_class="temperature"),
            ha_state("sensor.power", "12.0", device_class="power"),
        ]
    )
    snapshot = store.observe()
    assert snapshot.ids() == [TEMP]
    entity = snapshot.find(TEMP)
    assert entity is not None and entity.state.temperature == 22.5


# —— 动作 ——


async def test_turn_on_polls_until_state_arrives() -> None:
    """服务调用返回 200 之后才读状态：HA 的 200 不是"设备已执行"。"""
    store, fake = store_with(
        [ha_state(LIGHT, "off")],
        transition={LIGHT: ha_state(LIGHT, "on", brightness=128)},
    )
    entity = await store.turn_on(LIGHT)

    assert entity.state.power == "on"
    assert fake.posts[0][1] == "/api/services/light/turn_on"
    assert fake.posts[0][2] == {"entity_id": LIGHT}


async def test_set_brightness_uses_brightness_pct() -> None:
    store, fake = store_with(
        [ha_state(LIGHT, "off")],
        transition={LIGHT: ha_state(LIGHT, "on", brightness=128)},
    )
    entity = await store.set_brightness(LIGHT, 50)

    assert fake.posts[0][2] == {"entity_id": LIGHT, "brightness_pct": 50}
    assert entity.state.brightness == 50


async def test_set_brightness_zero_uses_turn_off() -> None:
    """HA 的 brightness_pct 不接受 0，所以"调到 0"必须翻译成 turn_off。"""
    store, fake = store_with(
        [ha_state(LIGHT, "on", brightness=128)],
        transition={LIGHT: ha_state(LIGHT, "off")},
    )
    await store.set_brightness(LIGHT, 0)
    assert fake.posts[0][1] == "/api/services/light/turn_off"


async def test_rejected_service_is_failed() -> None:
    def transport(method: str, path: str, payload: Any = None) -> Any:
        if path == "/api/states":
            return [ha_state(LIGHT, "off")]
        raise HaRejected(404, "Service not found")

    store = HaHomeStore("http://ha", "token", transport=transport)
    with pytest.raises(HomeError) as info:
        await store.turn_on(LIGHT)
    assert info.value.status is ActionStatus.FAILED
    assert "没有 light.turn_on 这个服务" in info.value.message


async def test_connection_loss_marks_everything_unavailable() -> None:
    """读不到状态时不能沿用旧值——那是"看起来是当前状态"的陈旧数据。"""

    calls = {"n": 0}

    def transport(method: str, path: str, payload: Any = None) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            return [ha_state(LIGHT, "on")]
        raise OSError("connection refused")

    store = HaHomeStore("http://ha", "token", transport=transport)
    first = store.observe().find(LIGHT)
    assert first is not None and first.state.power == "on"

    # 第二次观察：TTL 已过、刷新失败 → 全部标成不可达。
    store._fetched_at = 0.0  # 跳过缓存窗口：这条验的是"刷新失败"而不是 TTL
    entity = store.observe().find(LIGHT)
    assert entity is not None and entity.state.available is False


async def test_broker_error_is_unreachable_not_failed() -> None:
    """连不上 HA 与 HA 拒绝请求是两件事：前者等会儿再试，后者要改配置。"""

    def transport(method: str, path: str, payload: Any = None) -> Any:
        raise HaUnavailable("connection refused")

    store = HaHomeStore("http://ha", "token", transport=transport)
    store.observe()
    with pytest.raises(HomeError) as info:
        await store.turn_on(LIGHT)
    assert info.value.status is ActionStatus.UNREACHABLE


# —— 与 capability 层配合的两条新语义 ——


async def test_idempotent_turn_on_does_not_call_service() -> None:
    """灯已经亮着时说"开灯"：不发命令，直接成功。

    真实 HA 上这是最常见的一次交互。不发命令也意味着不会因为"状态没变"而误判超时。
    """
    store, fake = store_with([ha_state(LIGHT, "on", brightness=128)])
    outcome = await run(registry_for(store), "home_light_turn_on", {"target": LIGHT})

    assert outcome.is_error is False
    assert outcome.action is not None and outcome.action.status is ActionStatus.SUCCEEDED
    assert "已经是目标状态" in outcome.content
    assert fake.posts == []


async def test_unavailable_device_is_not_commanded() -> None:
    """离线设备不发命令：发了也只会得到"命令生效但没动"，而真实原因是它收不到。"""
    store, fake = store_with([ha_state(LIGHT, "unavailable")])
    outcome = await run(registry_for(store), "home_light_turn_on", {"target": LIGHT})

    assert outcome.is_error is True
    assert outcome.action is not None and outcome.action.status is ActionStatus.UNREACHABLE
    assert fake.posts == []
