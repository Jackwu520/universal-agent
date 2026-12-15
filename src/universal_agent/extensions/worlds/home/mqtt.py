"""Home World 的 MQTT 实现：`HomeStore` 的另一种底层。

`caps.py` 完全不知道这个文件存在——它只认 `HomeStore` 的五个动作 + 一次观察。
换成本文件的代价，是把 `build_home_tools(store)` 的 store 参数换掉，别的都不动。

## 为什么用 paho 的同步客户端而不是 aiomqtt

aiomqtt 更贴合这套 async 代码，但它依赖 `loop.add_reader()`，而 Windows 默认的
`ProactorEventLoop` 不支持这个方法；把全局事件循环换成 `SelectorEventLoop` 又会让
shell 工具的 `create_subprocess_shell` 直接 `NotImplementedError`。两个都不能牺牲，
所以选一个不依赖事件循环的客户端：

- paho 自己起一个网络线程（`loop_start()`），回调都在这条线程上；
- 状态缓存用 `threading.Condition` 保护，读写都是短临界区；
- 动作通过 `asyncio.to_thread` 进入，不阻塞事件循环。

代价是"回调线程"与"事件循环线程"并存。但这里的交界只有一处：**往缓存里写一个
不可变的 `Entity` 快照**。没有回调会去写事件流、调 LLM、改会话——那才是真正危险的形态。

## 一条铁律：publish 成功 ≠ 动作成功

`wait_for_publish()` 返回只证明 **broker 收下了消息**，不证明设备收到、更不证明它动了。
所以每个动作都要走完：

    publish → 等设备回报 state → 用最新状态回答

等不到回报就是 `TIMEOUT`；等到了但状态不符，交给 `caps.py` 的期望校验判 `MISMATCH`。
两种失败对模型的意义完全不同：前者"等一会儿再试"，后者"再发十次也一样"。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.worlds.home.model import (
    Entity,
    EntityType,
    HomeError,
    HomeSnapshot,
)

_LOGGER = logging.getLogger(__name__)

# set 的主题前缀与后缀在这里只出现一次：将来换约定（比如带 floor 层级）只改这两行。
_STATE_SUFFIX = "state"
_SET_SUFFIX = "set"


@dataclass(frozen=True, slots=True)
class _Slot:
    entity: Entity
    # 收到该实体 state 的次数。用它判断"设备回话了没有"，而不是判断"值变了没有"——
    # 设备卡住时会回报一份**内容不变**的状态，那正是我们要识别的 mismatch。
    seq: int
    # 最后一次收到该实体 state 的墙钟时间。只服务于**观测**（UI 的"数据更新时间"），
    # 不参与任何动作语义；动作判定依然只看 seq。
    at: float = 0.0


def topic_for(prefix: str, entity_id: str, suffix: str) -> str:
    """`light.living_room_main` + `set` → `home/light/living_room_main/set`。

    实体 id 用点分（跟 HA 一致），topic 用斜杠分（MQTT 的习惯）。两者互转只在这里发生。
    """
    kind, _, name = entity_id.partition(".")
    if not name:
        raise ValueError(f"entity_id must look like '<type>.<name>', got {entity_id!r}")
    return f"{prefix}/{kind}/{name}/{suffix}"


class MqttHomeStore:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 1883,
        *,
        prefix: str = "home",
        timeout_s: float = 3.0,
        username: str | None = None,
        password: str | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._prefix = prefix
        self._timeout = timeout_s

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._cache: dict[str, _Slot] = {}
        self._revision = 0

        self._client = mqtt.Client(
            CallbackAPIVersion.VERSION2,
            client_id=f"ua-home-{os.getpid()}-{uuid.uuid4().hex[:6]}",
        )
        if username:
            self._client.username_pw_set(username, password)
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message
        self._started = False

    # —— 生命周期 ——

    def start(self, *, wait_first_state: bool = True) -> None:
        """同步连接并订阅。幂等。

        为什么要等第一帧 state：不等的话，`Runtime.create()` 之后第一个 `home_observe`
        会返回一个**空世界**——模型看到"0 个实体"，然后拒绝执行任何操作。
        这个空窗期只有几百毫秒，但足以让第一次对话彻底跑偏。
        """
        if self._started:
            return
        try:
            self._client.connect(self._host, self._port, keepalive=30)
        except OSError as exc:
            raise HomeError(
                ActionStatus.UNREACHABLE, f"连不上 MQTT broker {self._host}:{self._port}（{exc}）"
            ) from exc
        self._client.loop_start()
        self._started = True

        deadline = time.monotonic() + self._timeout
        while not self._client.is_connected() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not self._client.is_connected():
            self.close()
            raise HomeError(
                ActionStatus.UNREACHABLE, f"MQTT broker {self._host}:{self._port} 没有完成握手"
            )

        if wait_first_state:
            with self._cond:
                got = self._cond.wait_for(lambda: bool(self._cache), timeout=self._timeout)
            if not got:
                _LOGGER.warning(
                    "no state received on %s/+/+/%s within %.1fs; the world looks empty",
                    self._prefix,
                    _STATE_SUFFIX,
                    self._timeout,
                )

    def close(self) -> None:
        if not self._started:
            return
        self._started = False
        self._client.loop_stop()
        self._client.disconnect()

    # —— 回调（paho 网络线程） ——

    def _on_connect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: Any,
        reason_code: Any,
        properties: Any = None,
    ) -> None:
        if reason_code.is_failure:
            _LOGGER.error("mqtt connect failed: %s", reason_code)
            return
        client.subscribe(f"{self._prefix}/+/+/{_STATE_SUFFIX}", qos=1)

    def _on_message(self, client: mqtt.Client, userdata: Any, message: Any) -> None:
        try:
            payload = json.loads(message.payload.decode("utf-8"))
            entity = Entity.model_validate(payload)
        except Exception:
            # 一条坏消息不该让整个世界失联。记下来，继续听。
            _LOGGER.warning("bad state payload on %s: %r", message.topic, message.payload[:120])
            return
        with self._cond:
            previous = self._cache.get(entity.entity_id)
            self._cache[entity.entity_id] = _Slot(
                entity=entity,
                seq=(previous.seq + 1 if previous else 1),
                at=time.time(),
            )
            self._revision += 1
            self._cond.notify_all()

    # —— 观测元数据（只读，不触碰动作语义；Web API 用，D-042 批准） ——

    @property
    def is_connected(self) -> bool:
        """broker 当前是否处于已连接状态。连接断开时页面必须能和"设备离线"区分开。"""
        return self._started and self._client.is_connected()

    def updated_at(self) -> dict[str, float]:
        """entity_id → 最后一次收到 state 的墙钟时间（Unix 秒）。

        返回的是快照副本；调用方拿到后缓存怎么用都影响不了内部状态。
        """
        with self._lock:
            return {entity_id: slot.at for entity_id, slot in self._cache.items()}

    # —— HomeStore ——

    def observe(self) -> HomeSnapshot:
        """读缓存，不发请求。

        观察不该有延迟：模型每一步都要看一眼当前状态，如果每次观察都要等一个网络往返，
        一个五步的家居任务会多出五秒。缓存由订阅维持，它可能比设备晚几十毫秒——
        这个误差用 `revision` 暴露出来，而不是假装不存在。
        """
        with self._lock:
            entities = [slot.entity.model_copy(deep=True) for slot in self._cache.values()]
            return HomeSnapshot(revision=self._revision, entities=entities)

    async def turn_on(self, target: str) -> Entity:
        return await self._act(target, {"power": "on"}, EntityType.LIGHT, "开灯")

    async def turn_off(self, target: str) -> Entity:
        return await self._act(target, {"power": "off"}, EntityType.LIGHT, "关灯")

    async def set_brightness(self, target: str, level: int) -> Entity:
        return await self._act(target, {"brightness": level}, EntityType.LIGHT, "调亮度")

    async def lock(self, target: str) -> Entity:
        return await self._act(target, {"locked": True}, EntityType.LOCK, "上锁")

    async def unlock(self, target: str) -> Entity:
        return await self._act(target, {"locked": False}, EntityType.LOCK, "开锁")

    # —— 内部 ——

    async def _act(
        self, target: str, payload: dict[str, object], expected: EntityType, action: str
    ) -> Entity:
        return await asyncio.to_thread(self._publish_and_wait, target, payload, expected, action)

    def _publish_and_wait(
        self, target: str, payload: dict[str, object], expected: EntityType, action: str
    ) -> Entity:
        """publish → 等回话 → 返回最新状态。失败抛 `HomeError`。

        整个过程跑在 `to_thread` 里：它是阻塞的（要等设备回报），而事件循环不能等。
        """
        with self._lock:
            slot = self._cache.get(target)
            if slot is None:
                known = "、".join(sorted(self._cache)) or "（还没有任何设备上报状态）"
                raise HomeError(
                    ActionStatus.FAILED,
                    f"未知实体 {target}。当前已知：{known}（可先调 home_observe）",
                )
            if slot.entity.type is not expected:
                raise HomeError(
                    ActionStatus.FAILED,
                    f"{slot.entity.name}（{target}）是 {slot.entity.type}，不能执行「{action}」",
                )
            before = slot.seq

        topic = topic_for(self._prefix, target, _SET_SUFFIX)
        info = self._client.publish(topic, json.dumps(payload), qos=1)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise HomeError(ActionStatus.FAILED, f"发布失败（rc={info.rc}）")
        try:
            info.wait_for_publish(timeout=self._timeout)
        except Exception as exc:  # paho 在超时时抛 RuntimeError
            raise HomeError(
                ActionStatus.TIMEOUT, f"命令没能发到 broker（{self._timeout}s，{exc}）"
            ) from exc

        with self._cond:
            # 等"设备回话"，不是等"值变化"：卡住的设备会回报一份内容不变的状态，
            # 那正是要交给 caps 层判 mismatch 的情形。
            replied = self._cond.wait_for(
                lambda: (cur := self._cache.get(target)) is not None and cur.seq > before,
                timeout=self._timeout,
            )
            if not replied:
                raise HomeError(
                    ActionStatus.TIMEOUT,
                    f"{target} 在 {self._timeout}s 内没有回报状态（命令可能已送达但没有响应）",
                )
            return self._cache[target].entity.model_copy(deep=True)


__all__ = ["MqttHomeStore", "topic_for"]
