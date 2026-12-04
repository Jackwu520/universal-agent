"""Wokwi ESP32 灯的 Python 等价设备。

它存在的理由很具体：**在拿到 Wokwi 模拟器之前，先把固件的 MQTT 契约跑通**。
所以它逐字复制 `iot/wokwi/esp32_light/src/main.cpp` 的行为——同一个 topic、
同一份 payload、同一套设备侧规则、同一份完整 Entity。区别只有一个：
GPIO/PWM 在这里是内存里的一对变量。

这样做的价值不在于"又一个 mock"，而在于：一旦切换到 Wokwi，要换的只有
"谁在说话"，`MqttHomeStore` 与 `caps.py` 一行都不用改。如果这里能跑通、
Wokwi 跑不通，那问题一定在固件或网络，而不在 Agent 侧——故障域被切开了。

契约（与 iot/README.md 一致）：

    set    {prefix}/light/living_room_main/set     {"power":"on"} / {"power":"off"} / {"brightness":50}
    state  {prefix}/light/living_room_main/state   完整 Entity，retained，qos1

用法：

    python iot/python/esp32_light.py                    # 127.0.0.1:1883，prefix=home
    python iot/python/esp32_light.py --prefix esp32test  # 测试隔离用，避免和 virtual_home 抢同一个实体

注意：这个设备与 `scripts/virtual_home.py` 都会发布 `light.living_room_main`，
**不要同时运行在同一个 prefix 下**——两个设备抢一个实体，观察结果会取决于谁后发。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

# —— 与固件逐字对应的常量 ——

ENTITY_ID = "light.living_room_main"
ENTITY_TYPE = "light"
ENTITY_NAME = "客厅灯（ESP32）"
ENTITY_METADATA = {"room": "living_room", "source": "wokwi"}
LED_PIN = 2  # 仅出现在日志里，用来提醒"这在固件里是 GPIO2"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 1883
DEFAULT_PREFIX = "home"


def log(message: str) -> None:
    """日志走 stderr：stdout 只留给 `ready` 一个信号，启动脚本靠它同步。"""
    print(f"[esp32-light] {message}", file=sys.stderr, flush=True)


class Esp32Light:
    def __init__(self, prefix: str) -> None:
        self._prefix = prefix
        # 初值与固件一致：关着，亮度 100（关灯状态下说"开灯"直接给满亮度）。
        self._power = False
        self._brightness = 100
        self._client: mqtt.Client | None = None

    # —— 主题 ——

    def _topic(self, suffix: str) -> str:
        kind, _, name = ENTITY_ID.partition(".")
        return f"{self._prefix}/{kind}/{name}/{suffix}"

    # —— 状态 ——

    def payload(self) -> dict[str, Any]:
        """完整 Entity。字段与 `worlds/home/model.py` 的 Entity 一一对应。"""
        return {
            "entity_id": ENTITY_ID,
            "type": ENTITY_TYPE,
            "name": ENTITY_NAME,
            "metadata": dict(ENTITY_METADATA),
            "state": {
                "power": "on" if self._power else "off",
                "brightness": self._brightness,
            },
        }

    def publish_state(self) -> None:
        assert self._client is not None
        # retained：真实设备都这么做，新订阅者一上来就能看到当前状态。
        self._client.publish(
            self._topic("state"),
            json.dumps(self.payload(), ensure_ascii=False),
            qos=1,
            retain=True,
        )

    # —— 命令 ——

    def handle_set(self, payload: dict[str, Any]) -> None:
        if "power" in payload:
            value = payload["power"]
            if value == "on":
                self._power = True
                if self._brightness == 0:
                    self._brightness = 100
            elif value == "off":
                self._power = False

        if "brightness" in payload:
            level = int(payload["brightness"])
            self._brightness = max(0, min(100, level))
            # 设备侧规则：亮度决定开关。这条规则属于"固件"，不属于传输层。
            self._power = self._brightness > 0

        # 无论状态变没变都要回报：设备沉默会让上层误判 TIMEOUT 而不是 MISMATCH。
        self.publish_state()
        log(
            f"set {payload} => power={'on' if self._power else 'off'} "
            f"brightness={self._brightness}（GPIO{LED_PIN} duty="
            f"{self._duty()}）"
        )

    def _duty(self) -> int:
        """固件里的 map(brightness, 0, 100, 0, 255)。只用于日志，说明 PWM 语义。"""
        if not self._power:
            return 0
        return round(self._brightness * 255 / 100)

    # —— 连接 ——

    def attach(self, client: mqtt.Client) -> None:
        self._client = client
        client.on_connect = self._on_connect
        client.on_message = self._on_message

    def _on_connect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: Any,
        reason_code: Any,
        properties: Any = None,
    ) -> None:
        if reason_code.is_failure:
            log(f"mqtt connect failed: {reason_code}")
            return
        client.subscribe(self._topic("set"), qos=1)
        log(f"mqtt connected, subscribed {self._topic('set')}")
        # 连上立刻发一帧：Agent 可能比设备先启动，没有这一帧它会看到空世界。
        self.publish_state()
        print("ready", flush=True)

    def _on_message(self, client: mqtt.Client, userdata: Any, message: Any) -> None:
        if message.topic != self._topic("set"):
            return
        try:
            payload = json.loads(message.payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            log(f"bad command payload: {message.payload[:80]!r}")
            return
        if not isinstance(payload, dict):
            log(f"bad command payload (not an object): {payload!r}")
            return
        self.handle_set(payload)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wokwi ESP32 light 的 Python 等价设备")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--prefix",
        default=DEFAULT_PREFIX,
        help="MQTT 前缀。默认 home（与固件一致），测试时用别的值做隔离",
    )
    args = parser.parse_args(argv)

    device = Esp32Light(args.prefix)
    client = mqtt.Client(
        CallbackAPIVersion.VERSION2, client_id=f"esp32-light-{int(time.time())}"
    )
    device.attach(client)

    try:
        client.connect(args.host, args.port, keepalive=30)
    except OSError as exc:
        log(f"连不上 MQTT broker {args.host}:{args.port}（{exc}）")
        return 2

    client.loop_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
