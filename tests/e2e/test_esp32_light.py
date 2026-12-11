"""ESP32 灯的契约测试：Python 等价设备必须和固件说同一套语言。

这一组的作用不是"再测一次 MQTT"，而是**钉住 iot/ 里那份契约**：

- `set` 只带意图，`state` 必须是完整 Entity（少字段 store 会整条丢弃）；
- 设备收到命令后必回报，哪怕状态没变（否则 store 只能判 TIMEOUT，判不出 MISMATCH）；
- `brightness > 0` 必须同时把 `power` 置 `on`（capability 的期望校验查两个维度）。

它跑的是 `iot/python/esp32_light.py` —— 一个与 `src/main.cpp` 逐字同行为的设备。
将来换成 Wokwi 里的真机时，这一组应该原样通过；如果不过，说明固件偏离了契约，
而不是 Agent 侧有问题。

没有 broker 时整组跳过（集成测试，不是单元测试）。
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from _harness import harness_path
from typing import Any

import paho.mqtt.client as mqtt
import pytest
from paho.mqtt.enums import CallbackAPIVersion

from universal_agent.extensions.worlds.home.model import EntityType
from universal_agent.extensions.worlds.home.mqtt import MqttHomeStore

ROOT = Path(__file__).resolve().parents[2]
DEVICE = harness_path("iot", "python", "esp32_light.py")
HOST, PORT = "127.0.0.1", 1883
PREFIX = "esp32_test"

ENTITY_ID = "light.living_room_main"
TOPIC_STATE = f"{PREFIX}/light/living_room_main/state"
TOPIC_SET = f"{PREFIX}/light/living_room_main/set"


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
def device() -> Iterator[subprocess.Popen[str]]:
    proc = subprocess.Popen(
        [sys.executable, str(DEVICE), "--host", HOST, "--port", str(PORT), "--prefix", PREFIX],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "ready", "设备没有在 5s 内就绪"
    yield proc
    proc.terminate()
    proc.wait(timeout=5)


@pytest.fixture
def store(device: subprocess.Popen[str]) -> Iterator[MqttHomeStore]:
    instance = MqttHomeStore(HOST, PORT, prefix=PREFIX, timeout_s=3.0)
    instance.start()
    yield instance
    instance.close()


def capture_state(topic: str, expect: int = 1, timeout: float = 4.0) -> list[dict[str, Any]]:
    """用独立客户端收 state 帧，专门用来检查**载荷形状**。

    store 只关心"能不能解析成 Entity"，它不会告诉你设备到底发了几个字段。
    """
    frames: list[dict[str, Any]] = []
    done = threading.Event()

    client = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=f"cap-{time.time_ns()}")

    def on_message(_c: mqtt.Client, _u: Any, message: Any) -> None:
        frames.append(json.loads(message.payload.decode("utf-8")))
        if len(frames) >= expect:
            done.set()

    client.on_message = on_message
    client.connect(HOST, PORT, keepalive=10)
    client.loop_start()
    client.subscribe(topic, qos=1)
    try:
        yield_frames = frames
        done.wait(timeout)
        return yield_frames
    finally:
        client.loop_stop()
        client.disconnect()


def test_state_payload_is_a_complete_entity(device: subprocess.Popen[str]) -> None:
    """state 必须是完整 Entity，四个字段一个都不能少。

    这正是 D1 选择 A 的代价所在：固件里硬编码 name/room。契约一旦松动，
    `MqttHomeStore._on_message` 会静默丢弃消息，现象是"设备在线却一直超时"。
    """
    frames = capture_state(TOPIC_STATE, expect=1)
    # retained 帧在订阅后立刻到达（设备连上时已发布过一次）。
    assert frames, "没有收到任何 state 帧"
    entity = frames[0]
    assert set(entity) == {"entity_id", "type", "name", "metadata", "state"}
    assert entity["entity_id"] == ENTITY_ID
    assert entity["type"] == "light"
    assert entity["metadata"]["source"] == "wokwi"
    assert set(entity["state"]) == {"power", "brightness"}


async def test_observe_reads_device_state(store: MqttHomeStore) -> None:
    entity = store.observe().find(ENTITY_ID)
    assert entity is not None
    assert entity.type is EntityType.LIGHT
    # 固件初值：关着、亮度 100。
    assert entity.state.power == "off"
    assert entity.state.brightness == 100


async def test_turn_on_and_off_round_trip(store: MqttHomeStore) -> None:
    on = await store.turn_on(ENTITY_ID)
    assert on.state.power == "on"
    assert on.state.brightness == 100

    off = await store.turn_off(ENTITY_ID)
    assert off.state.power == "off"


async def test_set_brightness_reports_power_on(store: MqttHomeStore) -> None:
    """`brightness` 必须同时把 power 打开——这是设备侧规则，也是 caps 的期望前提。"""
    entity = await store.set_brightness(ENTITY_ID, 50)
    assert entity.state.brightness == 50
    assert entity.state.power == "on"


async def test_zero_brightness_turns_the_light_off(store: MqttHomeStore) -> None:
    await store.set_brightness(ENTITY_ID, 40)
    entity = await store.set_brightness(ENTITY_ID, 0)
    assert entity.state.brightness == 0
    assert entity.state.power == "off"


async def test_set_payload_carries_intent_only(device: subprocess.Popen[str]) -> None:
    """反向检查：下发的 set 只带意图（增量），不是完整实体。

    如果哪天有人把 set 也改成完整实体，设备固件就得理解 name/metadata——
    那等于要求每台设备复制 Agent 侧的世界模型。
    """
    received: list[dict[str, Any]] = []
    done = threading.Event()

    client = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=f"probe-{time.time_ns()}")
    client.on_message = lambda _c, _u, m: (received.append(json.loads(m.payload)), done.set())
    client.connect(HOST, PORT, keepalive=10)
    client.loop_start()
    client.subscribe(TOPIC_SET, qos=1)
    try:
        probe = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=f"pub-{time.time_ns()}")
        probe.connect(HOST, PORT, keepalive=10)
        probe.loop_start()
        probe.publish(TOPIC_SET, json.dumps({"brightness": 30}), qos=1)
        assert done.wait(4), "没有观察到下发的 set 消息"
        probe.loop_stop()
        probe.disconnect()
    finally:
        client.loop_stop()
        client.disconnect()

    assert received[0] == {"brightness": 30}
