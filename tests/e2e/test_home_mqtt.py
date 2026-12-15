"""MQTT 家居世界的真实闭环。

这一组用例不 mock 传输：真的连本机 mosquitto，真的起一个虚拟设备进程，
真的走一遍 `publish → 设备执行 → state 回报 → 期望校验`。

为什么值得起子进程：`publish` 成功只证明 broker 收下了消息。而家居世界最常见的两种故障——
"设备卡住"和"设备不回应"——只发生在**接收端**。用假 client 测，这两条永远测不到。

没有 broker 时整组跳过：这是集成测试，不是单元测试。
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import paho.mqtt.client as mqtt
import pytest
from _harness import harness_path
from paho.mqtt.enums import CallbackAPIVersion

from universal_agent.agent.intelligence.contracts.types import ToolCallBlock
from universal_agent.agent.kernel.types.clock import SystemClock
from universal_agent.extensions.capabilities.contracts.types import (
    ActionStatus,
    ToolContext,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.extensions.worlds.home import build_home_tools
from universal_agent.extensions.worlds.home.model import EntityType, HomeSnapshot
from universal_agent.extensions.worlds.home.mqtt import MqttHomeStore
from universal_agent.security.policy.permission import PermissionMode, Policy

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = harness_path("scripts", "virtual_home.py")
HOST, PORT = "127.0.0.1", 1883
# 用独立前缀：测试不该污染真实 `home/...` 主题，也不该被别的设备干扰。
PREFIX = "home_test"


def broker_available() -> bool:
    try:
        with socket.create_connection((HOST, PORT), timeout=0.5):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(
    not broker_available(), reason="需要本机 mosquitto（127.0.0.1:1883）"
)


@pytest.fixture
def virtual_home() -> Iterator[subprocess.Popen[str]]:
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "--host", HOST, "--port", str(PORT), "--prefix", PREFIX],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdout is not None
    # 脚本在设备就位后打印唯一一行 `ready`；不等它就是和启动竞速。
    line = proc.stdout.readline().strip()
    if line != "ready":
        proc.terminate()
        pytest.fail(f"virtual_home 没有就绪：{line!r}")
    yield proc
    proc.terminate()
    proc.wait(timeout=5)


@pytest.fixture
def store(virtual_home: subprocess.Popen[str]) -> Iterator[MqttHomeStore]:
    instance = MqttHomeStore(HOST, PORT, prefix=PREFIX, timeout_s=1.5)
    instance.start()
    yield instance
    instance.close()


def inject(entity_id: str, fault: str | None) -> None:
    """往 `.../inject` 发一条故障指令。模拟"设备卡住/失联"，不改任何代码路径。"""
    kind, _, name = entity_id.partition(".")
    client = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=f"inject-{time.time()}")
    client.connect(HOST, PORT)
    client.loop_start()
    info = client.publish(f"{PREFIX}/{kind}/{name}/inject", json.dumps({"fault": fault}), qos=1)
    info.wait_for_publish(timeout=2)
    time.sleep(0.2)  # 让设备进程处理完再返回，避免测试与它竞速
    client.loop_stop()
    client.disconnect()


async def call(store: MqttHomeStore, name: str, args: dict) -> ToolOutcome:
    registry = ToolRegistry()
    registry.extend(build_home_tools(store))
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=SystemClock())
    result = await executor.run(
        ToolCallBlock(id=f"c_{name}", name=name, arguments=args),
        ToolContext(session_id="s", turn=1, step=1),
    )
    return result.outcome


# —— 真实闭环 ——


async def test_observe_reads_states_published_by_the_device(store: MqttHomeStore) -> None:
    snapshot = store.observe()
    assert snapshot.revision > 0
    light = snapshot.find("light.living_room_main")
    assert light is not None
    assert light.type is EntityType.LIGHT
    assert light.metadata["room"] == "living_room"
    assert light.state.brightness == 60


async def test_turn_on_round_trip(store: MqttHomeStore) -> None:
    """publish → 虚拟设备执行 → 回报 state → 缓存更新 → 期望校验通过。"""
    outcome = await call(store, "home_light_turn_on", {"target": "light.living_room_main"})
    assert outcome.is_error is False
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.SUCCEEDED
    assert outcome.action.observed == {"power": "on", "brightness": 60, "available": True}

    # 读缓存也看到了：说明 state 是从设备回来的，不是本地改的。
    light = store.observe().find("light.living_room_main")
    assert light is not None and light.state.power == "on"


async def test_set_brightness_zero_turns_the_light_off(store: MqttHomeStore) -> None:
    """设备侧规则：亮度 0 就是关灯。客户端不替设备做这个决定。"""
    await call(
        store, "home_light_set_brightness", {"target": "light.living_room_strip", "level": 40}
    )
    lit = store.observe().find("light.living_room_strip")
    assert lit is not None and lit.state.power == "on"

    await call(
        store, "home_light_set_brightness", {"target": "light.living_room_strip", "level": 0}
    )
    light = store.observe().find("light.living_room_strip")
    assert light is not None
    assert light.state.power == "off"
    assert light.state.brightness == 0


async def test_lock_unlock_round_trip(store: MqttHomeStore) -> None:
    outcome = await call(store, "home_lock_unlock", {"target": "lock.front_door"})
    assert outcome.action is not None and outcome.action.status is ActionStatus.SUCCEEDED
    assert outcome.action.observed == {"locked": False, "available": True}
    await call(store, "home_lock_lock", {"target": "lock.front_door"})
    door = store.observe().find("lock.front_door")
    assert door is not None and door.state.locked is True


async def test_stuck_device_yields_mismatch(store: MqttHomeStore) -> None:
    """设备收到命令、也回报了状态，但机械结构没动 → mismatch。

    如果只判 `is_error`，这条和"参数错"长得一样，模型会一直重发。
    """
    inject("lock.front_door", "stuck")
    try:
        outcome = await call(store, "home_lock_unlock", {"target": "lock.front_door"})
        assert outcome.is_error is True
        assert outcome.action is not None
        assert outcome.action.status is ActionStatus.MISMATCH
        assert "重发同样的命令不会有用" in outcome.content
        # 设备确实回话了（不是超时），只是状态没变。
        assert outcome.action.observed == {"locked": True, "available": True}
    finally:
        inject("lock.front_door", None)


async def test_silent_device_yields_timeout(store: MqttHomeStore) -> None:
    """设备完全不回应 → timeout。它和 mismatch 的区别是"有没有回话"。"""
    inject("light.living_room_strip", "silent")
    try:
        outcome = await call(store, "home_light_turn_on", {"target": "light.living_room_strip"})
        assert outcome.is_error is True
        assert outcome.action is not None
        assert outcome.action.status is ActionStatus.TIMEOUT
    finally:
        inject("light.living_room_strip", None)


async def test_unknown_entity_is_rejected_before_publishing(store: MqttHomeStore) -> None:
    outcome = await call(store, "home_light_turn_on", {"target": "light.garage"})
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.FAILED
    # 错误里给出已知实体，模型能自己纠正。
    assert "light.living_room_main" in outcome.content


async def test_scene_is_composed_from_store_primitives(store: MqttHomeStore) -> None:
    """场景在 caps 层用原语组合，MQTT store 不认识"回家"这个词。"""
    await call(store, "home_light_turn_on", {"target": "light.living_room_main"})
    outcome = await call(store, "home_scene", {"name": "away"})

    snapshot = HomeSnapshot.model_validate(outcome.value)
    lights = [e for e in snapshot.entities if e.type is EntityType.LIGHT]
    assert all(e.state.power == "off" for e in lights)
    door = snapshot.find("lock.front_door")
    assert door is not None and door.state.locked is True


async def test_brightness_expectation_includes_power(store: MqttHomeStore) -> None:
    """期望校验必须看两个维度。

    灯卡住时收到 `brightness=30` 会回报 `brightness=30, power=off`——只看亮度就通过了，
    "调了亮度但灯没亮"会被报成成功。这条用例是真实跑出来的 bug 的回归。
    """
    inject("light.living_room_strip", "stuck")
    try:
        # 初始 brightness 就是 30，正好命中"值本来就对、但灯没亮"的情形。
        outcome = await call(
            store, "home_light_set_brightness", {"target": "light.living_room_strip", "level": 30}
        )
        assert outcome.is_error is True
        assert outcome.action is not None
        assert outcome.action.status is ActionStatus.MISMATCH
        assert "没有点亮" in outcome.content
    finally:
        inject("light.living_room_strip", None)
