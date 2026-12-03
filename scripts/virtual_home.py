"""虚拟家居设备：一个独立进程，扮演真实设备。

它是**外部世界**，不是 Agent 的一部分——所以放在 `scripts/` 而不是 `worlds/home/`。
`worlds/home/mqtt.py` 通过 MQTT 跟它说话，跟对待一台真设备没有区别：
发 `.../set`，等 `.../state`，不等就超时。

设备行为刻意做得像真机：

- 收到命令后**一定会回报新状态**（哪怕状态没变）——真机也会这样，它不会"沉默地成功"；
- 灯有设备侧规则：`brightness=0` 就是关灯，`brightness>0` 就是开灯；
- `--stuck` 或 `inject` 可以让某台设备"收到命令、回报状态、但机械结构不动"，
  这是唯一能造出 `ActionResult.mismatch` 的方式。

用法：

    python scripts/virtual_home.py --port 1883 --prefix home
    python scripts/virtual_home.py --stuck lock.front_door     # 让门锁一开始就卡住

运行时注入故障（另一个终端）：

    mosquitto_pub -t home/lock/front_door/inject -m '{"fault": "stuck"}'
    mosquitto_pub -t home/lock/front_door/inject -m '{"fault": null}'
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

DEFAULT_PREFIX = "home"


def _entity(
    entity_id: str, kind: str, name: str, room: str, **state: Any
) -> dict[str, Any]:
    return {
        "entity_id": entity_id,
        "type": kind,
        "name": name,
        "metadata": {"room": room},
        "state": state,
    }


def initial_devices() -> dict[str, dict[str, Any]]:
    return {
        "light.living_room_main": _entity(
            "light.living_room_main", "light", "客厅主灯", "living_room",
            power="off", brightness=60,
        ),
        "light.living_room_strip": _entity(
            "light.living_room_strip", "light", "客厅氛围灯", "living_room",
            power="off", brightness=30,
        ),
        "lock.front_door": _entity(
            "lock.front_door", "lock", "入户门", "entrance", locked=True
        ),
        "sensor.living_room_temperature": _entity(
            "sensor.living_room_temperature", "sensor", "客厅温度", "living_room",
            temperature=22.0,
        ),
    }


class VirtualHome:
    def __init__(self, client: mqtt.Client, prefix: str, devices: dict[str, dict[str, Any]]) -> None:
        self._client = client
        self._prefix = prefix
        self._devices = devices
        self._faults: dict[str, str] = {}

    @property
    def client(self) -> mqtt.Client:
        return self._client

    # —— 主题 ——

    def _topic(self, entity_id: str, suffix: str) -> str:
        kind, _, name = entity_id.partition(".")
        return f"{self._prefix}/{kind}/{name}/{suffix}"

    def entity_from_topic(self, topic: str) -> str | None:
        # home/light/living_room_main/set → light.living_room_main
        parts = topic.split("/")
        if len(parts) != 4 or parts[0] != self._prefix:
            return None
        _, kind, name, _ = parts
        return f"{kind}.{name}"

    # —— 发布 ——

    def publish_state(self, entity_id: str) -> None:
        device = self._devices.get(entity_id)
        if device is None:
            return
        # `retain=True`：真实设备都这么做。新订阅者（比如刚启动的 Agent）一订阅就能
        # 拿到当前状态，不用等设备下一次上报——否则"观察"在重连后永远是空的。
        self._client.publish(
            self._topic(entity_id, "state"),
            json.dumps(device, ensure_ascii=False),
            qos=1,
            retain=True,
        )

    def publish_all(self) -> None:
        for entity_id in self._devices:
            self.publish_state(entity_id)

    # —— 收到命令 ——

    def handle_set(self, entity_id: str, payload: dict[str, Any]) -> None:
        device = self._devices.get(entity_id)
        if device is None:
            log(f"ignored set for unknown entity {entity_id}")
            return

        if self._faults.get(entity_id) == "silent":
            # 完全不回应：命令收到了，但连状态都不回报。客户端会等不到 → timeout。
            # 和 stuck 的区别是"设备还活着但没动" vs "设备像是掉线了"。
            log(f"{entity_id} is silent: no state published")
            return

        if self._faults.get(entity_id) == "stuck":
            # 关键：**回报状态，但不改变它**。真机卡住时就是这样——命令收下了、
            # 也能回应，只是机械结构没动。客户端据此判 mismatch，而不是 timeout。
            log(f"{entity_id} is stuck: replying with unchanged state")
            self.publish_state(entity_id)
            return

        state = device["state"]
        for key, value in payload.items():
            if key in state or key in {"power", "brightness", "locked", "temperature"}:
                state[key] = value

        # 设备侧规则：亮度 0 就是关灯。这条规则属于"设备固件"，不属于传输层——
        # 所以它在这里，而不在 MQTTStore 或 capability 层。
        if device["type"] == "light" and "brightness" in payload:
            level = int(state.get("brightness", 0))
            state["power"] = "on" if level > 0 else "off"

        log(f"{entity_id} <- {payload}  => {state}")
        self.publish_state(entity_id)

    def handle_inject(self, entity_id: str, payload: dict[str, Any]) -> None:
        fault = payload.get("fault")
        if fault is None:
            self._faults.pop(entity_id, None)
            log(f"{entity_id} fault cleared")
        else:
            self._faults[entity_id] = str(fault)
            log(f"{entity_id} fault = {fault}")


def log(message: str) -> None:
    """日志走 stderr：stdout 留给 `ready` 这一个信号，测试与启动脚本靠它判断就绪。"""
    print(f"[virtual-home] {message}", file=sys.stderr, flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Virtual home devices over MQTT")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=1883)
    parser.add_argument("--prefix", default=DEFAULT_PREFIX)
    parser.add_argument(
        "--stuck",
        action="append",
        default=[],
        metavar="ENTITY_ID",
        help="让某个设备一开始就卡住（收到命令但不改变状态），可重复",
    )
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    devices = initial_devices()
    client_id = f"ua-virtual-home-{os.getpid()}"
    home = VirtualHome(
        mqtt.Client(CallbackAPIVersion.VERSION2, client_id=client_id), args.prefix, devices
    )
    for entity_id in args.stuck:
        home.handle_inject(entity_id, {"fault": "stuck"})

    client = home.client

    def on_connect(c: mqtt.Client, userdata, flags, reason_code, properties=None) -> None:
        if reason_code.is_failure:
            log(f"connect failed: {reason_code}")
            return
        c.subscribe(f"{args.prefix}/+/+/set", qos=1)
        c.subscribe(f"{args.prefix}/+/+/inject", qos=1)
        home.publish_all()
        # 唯一一行 stdout：启动方（测试 / 运维）靠它判断"设备已经就位"。
        print("ready", flush=True)

    def on_message(c: mqtt.Client, userdata, message) -> None:
        entity_id = home.entity_from_topic(message.topic)
        if entity_id is None:
            return
        try:
            payload = json.loads(message.payload.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            log(f"bad payload on {message.topic}: {message.payload[:80]!r}")
            return
        if message.topic.endswith("/inject"):
            home.handle_inject(entity_id, payload)
        else:
            home.handle_set(entity_id, payload)

    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(args.host, args.port, keepalive=30)
    client.loop_start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        client.loop_stop()
        client.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
