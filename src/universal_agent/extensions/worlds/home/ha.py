"""Home World 的第三种实现：Home Assistant。

它实现的是**同一个** `HomeStore`（五个动作 + 一次观察），所以 `caps.py` 一行不用改。
Agent 看不到 HA 的存在：工具还是 `home_light_turn_on`，参数还是 `target` + `level`。

三个必须按 HA 的真实行为处理的点：

1. **`POST /api/services/...` 返回 200 只代表请求被接受**。Zigbee、云端设备在响应返回时
   往往还没动。所以每个动作都要「发命令 → 轮询状态 → 由 capability 层判期望」。
2. **`state = "unavailable"` 是"设备失联"**，且属性会被清空。它必须映射成
   `EntityState.available = False`，否则离线的灯看起来就是"关着的灯"——
   这是安全问题，不是显示问题。
3. **`entity_id` 直接复用**。HA 的 `domain.object_id` 与本项目的 `entity_id` 形状完全一致，
   再加一个 `ha_entity_id` 字段等于让每个实体存两份相同的字符串。

用同步 `urllib` 而不是 aiohttp：观察是同步方法（读缓存），TTL 内不会发请求；
动作里的 HTTP 走 `asyncio.to_thread`，不阻塞事件循环。少一个依赖，也少一套连接池生命周期。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from universal_agent.extensions.capabilities.contracts.types import ActionStatus
from universal_agent.extensions.worlds.home.model import (
    Entity,
    EntityState,
    EntityType,
    HomeError,
    HomeSnapshot,
)

# HA 的 domain → 本项目的实体类别。不在这张表里的 domain 一律忽略：
# `switch` / `climate` / `cover` 要各自的状态映射，没有需求之前加进来只会制造
# "看起来支持、实际语义错"的实体。
_DOMAINS: dict[str, EntityType] = {
    "light": EntityType.LIGHT,
    "lock": EntityType.LOCK,
    "sensor": EntityType.SENSOR,
}

# 只认温度传感器。HA 的 sensor 有上百种 device_class，`EntityState` 目前只有 temperature。
_SENSOR_CLASSES = {"temperature"}

_OFFLINE_STATES = {"unavailable", "unknown"}

# (method, path, json payload) -> parsed json。只有三个动词：GET 状态、POST 服务。
type Transport = Callable[[str, str, Any], Any]


class HaUnavailable(Exception):
    """连不上 HA（网络、超时、连接被拒）。与"HA 返回 4xx"是两件事。"""


class HaRejected(Exception):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status = status
        self.body = body


class HaHomeStore:
    """`HomeStore` 的 Home Assistant 实现。

    `cache_ttl` 是观察的缓存窗口：一个 turn 里模型可能连续 `observe` 三四次，
    每次都打一次 `GET /api/states` 没有意义，而 1 秒的陈旧对"我刚让它开灯"这件事无影响。
    动作会**强制刷新**，所以动作之后的观察总是新的。
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout_s: float = 2.5,
        cache_ttl: float = 1.0,
        request_timeout_s: float = 6.0,
        transport: Transport | None = None,
    ) -> None:
        if not token:
            raise ValueError("Home Assistant 需要一个长期访问令牌（UA_HA_TOKEN）")
        self._base = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout_s
        self._ttl = cache_ttl
        self._request_timeout = request_timeout_s
        # 观察是同步的、可能被不同线程调用（工具在 to_thread 里跑），所以缓存要锁。
        self._lock = threading.Lock()
        self._entities: dict[str, Entity] = {}
        self._revision = 0
        self._fetched_at = 0.0
        self._reachable = True
        # 被忽略的实体数量：让模型知道"世界比它看到的大"，但不诱导它去操作。
        self._ignored = 0
        # HTTP 边界做成可替换的一层。测试因此不需要起 HA、也不需要打真实网络，
        # 而生产路径仍然只有一个实现（urllib）。
        self._send: Transport = transport or self._http

    def probe(self) -> int:
        """启动自检：连不上、或 token 无效，就在这里失败。

        不做这件事的后果是：服务正常启动，模型第一次 `home_observe` 得到 0 个实体，
        然后告诉用户"你家里没有设备"——一个配置错误伪装成了一次真实的观察结果。
        """
        try:
            raw = self._request("GET", "/api/states")
        except HaUnavailable as exc:
            raise ValueError(f"连不上 Home Assistant（{self._base}）：{exc}") from exc
        except HaRejected as exc:
            hint = "（令牌无效或过期？）" if exc.status in {401, 403} else ""
            raise ValueError(
                f"Home Assistant 拒绝了 {self._base} 的请求：HTTP {exc.status}{hint}"
            ) from exc
        if not isinstance(raw, list):
            raise ValueError(f"Home Assistant 返回了非预期的 /api/states：{raw!r}")
        self._refresh(force=True)
        return len(self._entities)

    # —— HomeStore ——

    def observe(self) -> HomeSnapshot:
        self._refresh(force=False)
        with self._lock:
            return HomeSnapshot(revision=self._revision, entities=list(self._entities.values()))

    async def turn_on(self, target: str) -> Entity:
        return await self._act(target, "light", "turn_on", {}, _is_on)

    async def turn_off(self, target: str) -> Entity:
        return await self._act(target, "light", "turn_off", {}, _is_off)

    async def set_brightness(self, target: str, level: int) -> Entity:
        # HA 没有"设置亮度"这个语义动作：调亮度就是 turn_on 带 brightness_pct。
        # 0 必须走 turn_off，因为 brightness_pct 的合法区间不含 0。
        if level <= 0:
            return await self._act(
                target, "light", "turn_off", {}, lambda e: e.state.power == "off"
            )
        return await self._act(
            target,
            "light",
            "turn_on",
            {"brightness_pct": level},
            lambda e: e.state.power == "on" and e.state.brightness == level,
        )

    async def lock(self, target: str) -> Entity:
        return await self._act(target, "lock", "lock", {}, lambda e: e.state.locked is True)

    async def unlock(self, target: str) -> Entity:
        return await self._act(target, "lock", "unlock", {}, lambda e: e.state.locked is False)

    # —— 动作 ——

    async def _act(
        self,
        target: str,
        domain: str,
        service: str,
        data: dict[str, Any],
        satisfied: Callable[[Entity], bool],
    ) -> Entity:
        entity = self._require(target, domain)
        if not entity.state.available:
            raise HomeError(
                ActionStatus.UNREACHABLE,
                f"{entity.name}（{target}）当前不可达（HA 报告 unavailable），命令没有下发",
            )

        payload = {"entity_id": target, **data}
        try:
            await asyncio.to_thread(
                self._request, "POST", f"/api/services/{domain}/{service}", payload
            )
        except HaUnavailable as exc:
            raise HomeError(
                ActionStatus.UNREACHABLE, f"连不上 Home Assistant（{exc}），命令没有下发"
            ) from exc
        except HaRejected as exc:
            if exc.status == 404:
                raise HomeError(
                    ActionStatus.FAILED, f"Home Assistant 没有 {domain}.{service} 这个服务"
                ) from exc
            raise HomeError(
                ActionStatus.FAILED,
                f"Home Assistant 拒绝了这次调用（HTTP {exc.status}）：{exc.body[:120]}",
            ) from exc

        return await self._await_state(target, satisfied)

    async def _await_state(self, target: str, satisfied: Callable[[Entity], bool]) -> Entity:
        """等到状态满足期望，或等到超时。

        超时时返回**读到的最后一个状态**而不是抛错：capability 层会拿它判 `mismatch`
        （"命令生效了但设备没动"），这比一律报 `timeout` 有用——后者会说"结果未知"，
        而实际上我们知道结果。
        """
        deadline = time.monotonic() + self._timeout
        last = self._cached(target)
        while time.monotonic() < deadline:
            await asyncio.sleep(0.15)
            await asyncio.to_thread(self._refresh, force=True)
            current = self._cached(target)
            if current is None:
                continue
            last = current
            if satisfied(current):
                return current
        if last is None:
            raise HomeError(
                ActionStatus.TIMEOUT, f"{target}：命令已发出，但读不到它的状态（HA 无响应）"
            )
        return last

    # —— 观察 ——

    def _refresh(self, *, force: bool) -> None:
        now = time.monotonic()
        if not force and now - self._fetched_at < self._ttl:
            return
        try:
            raw = self._request("GET", "/api/states")
        except (HaUnavailable, HaRejected):
            # 读不到状态时**不保留旧值当新值**：把所有实体标成不可达。
            # 否则门实际是开的、缓存里还是 locked=true，Agent 会告诉用户"门锁着"。
            with self._lock:
                self._reachable = False
                self._fetched_at = now
                self._entities = {
                    key: _mark_unavailable(entity) for key, entity in self._entities.items()
                }
            return

        if not isinstance(raw, list):
            return

        parsed: dict[str, Entity] = {}
        ignored = 0
        for item in raw:
            if not isinstance(item, dict):
                continue
            entity = _to_entity(item)
            if entity is None:
                ignored += 1
                continue
            parsed[entity.entity_id] = entity

        with self._lock:
            # 恢复连接也算一次变化：否则"从失联中回来"在 revision 上看不出来。
            changed = _differs(self._entities, parsed) or not self._reachable
            self._entities = parsed
            self._ignored = ignored
            self._fetched_at = now
            self._reachable = True
            if changed:
                self._revision += 1

    # —— 内部 ——

    def _cached(self, target: str) -> Entity | None:
        with self._lock:
            return self._entities.get(target)

    def _require(self, target: str, domain: str) -> Entity:
        if not self._reachable:
            raise HomeError(ActionStatus.UNREACHABLE, "连不上 Home Assistant，无法确认设备状态")
        entity = self._cached(target)
        if entity is None:
            # 可能是还没观察过（缓存空），也可能是 HA 那边刚加的实体。
            # 先刷一次再下结论，否则"没调 observe 直接动作"会得到误导性的错误。
            self._refresh(force=True)
            entity = self._cached(target)
        if entity is None:
            known = sorted(self._entities)[:6]
            raise HomeError(
                ActionStatus.FAILED,
                f"没有 {target} 这个实体。先 home_observe 看有哪些（例如 {', '.join(known)}）",
            )
        if entity.entity_id.split(".", 1)[0] != domain:
            raise HomeError(
                ActionStatus.FAILED,
                f"{target} 是 {entity.type}，不能执行 {domain} 的动作",
            )
        return entity

    def _request(self, method: str, path: str, payload: Any = None) -> Any:
        # transport 的 I/O 失败统一成 `HaUnavailable`：调用方只需要区分
        # "连不上"和"被拒绝"，不需要认识 urllib 的七八种异常。
        try:
            return self._send(method, path, payload)
        except (OSError, TimeoutError) as exc:
            raise HaUnavailable(str(exc)) from exc

    def _http(self, method: str, path: str, payload: Any = None) -> Any:
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            self._base + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self._request_timeout) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raise HaRejected(exc.code, exc.read().decode("utf-8", "replace")) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise HaUnavailable(str(exc)) from exc
        if not body:
            return None
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return None


def _is_on(entity: Entity) -> bool:
    return entity.state.power == "on"


def _is_off(entity: Entity) -> bool:
    return entity.state.power == "off"


def _mark_unavailable(entity: Entity) -> Entity:
    return entity.model_copy(update={"state": entity.state.model_copy(update={"available": False})})


def _differs(before: dict[str, Entity], after: dict[str, Entity]) -> bool:
    if before.keys() != after.keys():
        return True
    return any(before[key].state.model_dump() != after[key].state.model_dump() for key in after)


def _to_entity(raw: dict[str, Any]) -> Entity | None:
    """HA 的 state 对象 → 本项目的 Entity。不认识的返回 None。"""
    entity_id = raw.get("entity_id")
    if not isinstance(entity_id, str) or "." not in entity_id:
        return None
    domain, _, object_id = entity_id.partition(".")
    entity_type = _DOMAINS.get(domain)
    if entity_type is None:
        return None

    attributes = raw.get("attributes")
    attributes = attributes if isinstance(attributes, dict) else {}
    state = raw.get("state")
    if not isinstance(state, str):
        state = "unknown"
    available = state not in _OFFLINE_STATES

    name = attributes.get("friendly_name")
    if not isinstance(name, str) or not name:
        name = object_id.replace("_", " ")

    metadata: dict[str, str] = {}
    area = attributes.get("area_id") or attributes.get("area")
    if isinstance(area, str) and area:
        metadata["room"] = area

    if not available:
        # 离线时**不填 power/locked**。填成 off 会让"设备失联"看起来像"设备关着"，
        # 而这两件事对用户意味着完全不同的东西。
        return Entity(
            entity_id=entity_id,
            type=entity_type,
            name=name,
            metadata=metadata,
            state=EntityState(available=False),
        )

    parsed = EntityState(available=available)
    if entity_type is EntityType.LIGHT:
        parsed.power = "on" if state == "on" else "off"
        brightness = attributes.get("brightness")
        if isinstance(brightness, (int, float)) and brightness > 0:
            # HA 用 0-255，这里用 0-100。换算放在适配层，模型不需要知道 255。
            parsed.brightness = max(1, min(100, round(float(brightness) / 255 * 100)))
    elif entity_type is EntityType.LOCK:
        if state in {"locked", "locking"}:
            parsed.locked = True
        elif state in {"unlocked", "unlocking"}:
            parsed.locked = False
    else:  # sensor
        if attributes.get("device_class") not in _SENSOR_CLASSES:
            return None
        try:
            parsed.temperature = float(state)
        except (TypeError, ValueError):
            return None

    return Entity(entity_id=entity_id, type=entity_type, name=name, metadata=metadata, state=parsed)


__all__ = ["HaHomeStore", "HaRejected", "HaUnavailable", "Transport"]
