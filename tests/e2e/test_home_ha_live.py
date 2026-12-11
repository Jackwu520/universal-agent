"""真实 Home Assistant 的冒烟测试（`pytest -m live`，默认不进 CI）。

与 `test_home_ha.py` 的分工：那边用假 transport 验**映射与轮询逻辑**，
这边验**只有真实 HA 才会暴露的东西**——实体 id 的形状、brightness 的 0-255 口径、
`unavailable` 的真实写法，以及"服务调用返回 200 之后状态到底变了没有"。

没有本地实例或没有 token 时整组跳过，不伪装通过。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from universal_agent.extensions.worlds.home.ha import HaHomeStore
from universal_agent.extensions.worlds.home.model import EntityType

pytestmark = pytest.mark.live


def load_env() -> dict[str, str]:
    env = dict(os.environ)
    env_path = Path(__file__).resolve().parents[2] / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            env.setdefault(key.strip(), value.strip())
    return env


@pytest.fixture(scope="module")
def store() -> HaHomeStore:
    env = load_env()
    token = env.get("UA_HA_TOKEN", "")
    if not token:
        pytest.skip("未配置 UA_HA_TOKEN")
    instance = HaHomeStore(env.get("UA_HA_URL", "http://127.0.0.1:8123"), token)
    try:
        instance.probe()
    except ValueError as exc:
        pytest.skip(f"Home Assistant 不可用：{exc}")
    return instance


def test_observe_sees_real_entities(store: HaHomeStore) -> None:
    snapshot = store.observe()
    assert snapshot.entities, "HA 连上了但一个实体都没映射出来，检查 demo 集成是否启用"
    for entity in snapshot.entities:
        assert "." in entity.entity_id
        assert entity.type in {EntityType.LIGHT, EntityType.LOCK, EntityType.SENSOR}
        assert entity.name


def test_light_round_trip(store: HaHomeStore) -> None:
    """真实链路上的开/关：每次都以"读回来的状态"为准，不以服务调用返回为准。"""
    lights = [e for e in store.observe().entities if e.type is EntityType.LIGHT]
    if not lights:
        pytest.skip("HA 里没有可映射的灯")
    target = lights[0].entity_id

    off = store.turn_off(target)
    assert off.state.power == "off"

    on = store.turn_on(target)
    assert on.state.power == "on"

    again = store.turn_off(target)
    assert again.state.power == "off"


def test_brightness_uses_percentage(store: HaHomeStore) -> None:
    """HA 用 0-255，本项目用 0-100。这一条防的是"单位没换算"这种静默错误。"""
    dimmable = [
        e
        for e in store.observe().entities
        if e.type is EntityType.LIGHT and e.state.brightness is not None
    ]
    if not dimmable:
        pytest.skip("HA 里的灯都不支持亮度")
    target = dimmable[0].entity_id

    entity = store.set_brightness(target, 40)
    assert entity.state.power == "on"
    # 0-255 → 0-100 的往返会有 ±2 的取整误差，这是换算本身的精度，不是 bug。
    assert entity.state.brightness is not None
    assert abs(entity.state.brightness - 40) <= 2


def test_lock_round_trip(store: HaHomeStore) -> None:
    locks = [e for e in store.observe().entities if e.type is EntityType.LOCK]
    if not locks:
        pytest.skip("HA 里没有可映射的门锁")
    target = locks[0].entity_id

    locked = store.lock(target)
    assert locked.state.locked is True

    unlocked = store.unlock(target)
    assert unlocked.state.locked is False

    store.lock(target)  # 收尾：别把 demo 门留在开着
