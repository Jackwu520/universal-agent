"""操作轨迹总线：把真实的桌面/浏览器动作从执行处送到可视化层（桌面桌宠）。

为什么放 kernel：它既不是业务状态，也不是持久事件——只是"此刻正在发生什么"的
进程内广播。发射方在 `world`（`app_control` / `browser_*`），消费方在 `interfaces`
（`GET /pet/trajectory` 的 SSE）。两端都不该反过来认识对方，kernel 是共同汇点。

语义：

- **只广播，不落盘**；进程内环形缓冲保留最近 `maxlen` 条，后到的消费方可以从
  `since` 补齐（SSE 断线重连）。
- **不阻塞发射方**：publish 只在锁内改 `seq` 与追加缓冲；订阅方自己轮询
  `recent(since)`，不在发布线程里执行回调——桌面自动化停顿不该由可视化引起。
- `payload` 必须是 JSON 可序列化的 dict：它会原样进入 SSE 帧（浮点坐标、字符串、
  数字；不放 bytes / 对象 / 密钥）。发射方对文本负责裁剪，本模块不再猜测哪些字段敏感。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

DEFAULT_MAXLEN = 512


@dataclass(frozen=True, slots=True)
class TrajectoryEvent:
    """一次真实动作的可视化描述。`kind` 决定消费方怎么解读 `payload`。"""

    seq: int
    kind: str
    session_id: str = ""
    turn: int = 0
    step: int = 0
    source: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    ts: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "kind": self.kind,
            "session_id": self.session_id,
            "turn": self.turn,
            "step": self.step,
            "source": self.source,
            "payload": self.payload,
            "ts": self.ts,
        }


class TrajectoryBus:
    """进程内轨迹环形缓冲 + 递增序号。线程安全（`publish` 与 `recent` 可并发）。"""

    def __init__(self, *, maxlen: int = DEFAULT_MAXLEN) -> None:
        if maxlen <= 0:
            raise ValueError("maxlen must be positive")
        self._events: deque[TrajectoryEvent] = deque(maxlen=maxlen)
        self._maxlen = maxlen
        self._seq = 0
        self._lock = threading.Lock()

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    def publish(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        session_id: str = "",
        turn: int = 0,
        step: int = 0,
        source: str = "",
    ) -> TrajectoryEvent:
        """追加一条轨迹并返回它。序号从 1 起单调递增（0 表示"还没有任何事件"）。"""
        with self._lock:
            self._seq += 1
            event = TrajectoryEvent(
                seq=self._seq,
                kind=kind,
                session_id=session_id,
                turn=int(turn),
                step=int(step),
                source=source,
                payload=dict(payload) if payload else {},
                ts=time.time(),
            )
            self._events.append(event)
            return event

    def recent(
        self,
        since: int = 0,
        *,
        session_id: str | None = None,
        limit: int = 256,
    ) -> list[dict[str, Any]]:
        """返回 `seq > since` 的事件（按序号升序，至多 `limit` 条）。

        `session_id` 为 None 表示不过滤（可视化层自己决定看哪个会话）；
        给空串则只匹配"没有会话归属"的事件——两者语义不同，别合并。
        """
        if limit <= 0:
            return []
        with self._lock:
            events = [event for event in self._events if event.seq > since]
        if session_id is not None:
            events = [event for event in events if event.session_id == session_id]
        return [event.as_dict() for event in events[:limit]]

    def clear(self) -> None:
        """清空缓冲（测试隔离用）；序号不回退，避免订阅方把新事件误判为旧事件。"""
        with self._lock:
            self._events.clear()


#: 进程级单例：world 的发布方与 interfaces 的读取方共用同一份。
default_bus = TrajectoryBus()


def publish_trajectory(
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    session_id: str = "",
    turn: int = 0,
    step: int = 0,
    source: str = "",
) -> TrajectoryEvent:
    """向默认总线发一条轨迹。发射方应把调用包在 `suppress(Exception)` 里——
    可视化失败不能影响真实动作。"""
    return default_bus.publish(
        kind, payload, session_id=session_id, turn=turn, step=step, source=source
    )


def recent_trajectory(
    since: int = 0, *, session_id: str | None = None, limit: int = 256
) -> list[dict[str, Any]]:
    return default_bus.recent(since, session_id=session_id, limit=limit)
