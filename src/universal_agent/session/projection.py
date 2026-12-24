"""投影：从事件流算出的只读视图。

投影是**派生**的：删掉索引、重启进程，都能从 jsonl 重新算出来。这条性质决定了它不能
成为事实来源——任何写操作都必须回到事件流。

V1 只注册 8 个 key（会话列表 / 状态条 / 成本角标够用了）。框架做成注册表，
后面加 key 不碰 Core。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from universal_agent.model.types import Usage
from universal_agent.session.events import (
    SessionEvent,
    SessionEventType,
    TurnEndReason,
    int_field,
)
from universal_agent.session.surface import fold_surface

ProjectionFn = Callable[[Sequence[SessionEvent]], Any]


class ProjectionRegistry:
    def __init__(self) -> None:
        self._fns: dict[str, ProjectionFn] = {}
        self._cache: dict[tuple[str, int], Any] = {}

    def register(self, name: str, fn: ProjectionFn) -> None:
        if name in self._fns:
            raise ValueError(f"projection already registered: {name}")
        self._fns[name] = fn

    def compute(self, name: str, events: Sequence[SessionEvent]) -> Any:
        fn = self._fns.get(name)
        if fn is None:
            raise KeyError(f"unknown projection: {name}")
        key = (name, events[-1].seq if events else -1)
        if key not in self._cache:
            self._cache[key] = fn(events)
        return self._cache[key]

    def compute_all(self, events: Sequence[SessionEvent]) -> dict[str, Any]:
        return {name: self.compute(name, events) for name in self._fns}

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._fns)


def default_registry() -> ProjectionRegistry:
    registry = ProjectionRegistry()
    registry.register("title", _title)
    registry.register("status", _status)
    registry.register("message_count", _message_count)
    registry.register("last_turn", _last_turn)
    registry.register("tool_call_count", _tool_call_count)
    registry.register("usage", _usage)
    registry.register("model", _model)
    registry.register("preview", _preview)
    registry.register("todos", latest_todos)
    # 目标和计划一样属于"外部状态"：刷新、重启、导出，看到的必须是同一个。
    registry.register("goal", goal_of)
    # 规划模式开关：状态同样只从事件流投影，不另存内存标志。
    registry.register("plan_mode", plan_mode_of)
    return registry


def _title(events: Sequence[SessionEvent]) -> str | None:
    for event in events:
        if event.type is SessionEventType.SESSION_CREATED:
            title = event.data.get("title")
            return str(title) if title else None
    return None


def _status(events: Sequence[SessionEvent]) -> str:
    open_turn = False
    last_reason: TurnEndReason | None = None
    for event in events:
        if event.type is SessionEventType.TURN_START:
            open_turn = True
        elif event.type is SessionEventType.TURN_END:
            open_turn = False
            reason = event.data.get("reason")
            if isinstance(reason, str):
                try:
                    last_reason = TurnEndReason(reason)
                except ValueError:
                    last_reason = None
    if open_turn:
        return "running"
    if last_reason is TurnEndReason.ERROR:
        return "error"
    return "idle"


def _message_count(events: Sequence[SessionEvent]) -> int:
    return len(fold_surface(events))


def _last_turn(events: Sequence[SessionEvent]) -> int:
    return max((int_field(event.data, "turn") for event in events), default=0)


def _tool_call_count(events: Sequence[SessionEvent]) -> int:
    return sum(1 for event in events if event.type is SessionEventType.TOOL_CALL)


def _usage(events: Sequence[SessionEvent]) -> dict[str, int]:
    total = Usage()
    for event in events:
        raw = event.data.get("usage")
        if isinstance(raw, dict):
            total = total + Usage.model_validate(raw)
    return {
        "input_tokens": total.input_tokens,
        "output_tokens": total.output_tokens,
        "cache_read_tokens": total.cache_read_tokens,
        "cache_write_tokens": total.cache_write_tokens,
    }


def _model(events: Sequence[SessionEvent]) -> str | None:
    model: str | None = None
    for event in events:
        if event.type is SessionEventType.ASSISTANT_MESSAGE:
            value = event.data.get("model")
            if isinstance(value, str):
                model = value
    return model


def _preview(events: Sequence[SessionEvent]) -> str | None:
    preview: str | None = None
    for event in events:
        if event.type is not SessionEventType.USER_MESSAGE:
            continue
        message = event.message()
        text = getattr(message, "text", "")
        if text:
            preview = text[:80]
    return preview


def latest_todos(events: Sequence[SessionEvent]) -> list[dict[str, Any]]:
    """当前计划 = 最后一条 `todo/update` 的列表。

    取最后一条而不是合并：每次写入都是全量快照，合并反而会把已删除的项粘回来。
    空列表既表示"没有计划"也表示"计划被清空"，两者对调用方是同一件事——
    都是从零开始，不需要区分。
    """
    todos: list[dict[str, Any]] = []
    for event in events:
        if event.type is not SessionEventType.TODO_UPDATE:
            continue
        raw = event.data.get("todos")
        if isinstance(raw, list):
            todos = [item for item in raw if isinstance(item, dict)]
    return todos


def plan_mode_of(events: Sequence[SessionEvent]) -> bool:
    """当前是否处于规划模式：倒序取最后一条 `plan/mode` 的 `enabled`。

    没有任何 `plan/mode` 事件时默认 `False`（旧日志/旧行为不受影响）；
    只有明确观察到 `enabled is True` 才视为开启（异常值一律按关闭处理）。
    """
    for event in reversed(events):
        if event.type is not SessionEventType.PLAN_MODE:
            continue
        return event.data.get("enabled") is True
    return False


def goal_of(events: Sequence[SessionEvent]) -> dict[str, Any] | None:
    """当前目标。返回 JSON 形态而不是 `Goal`：投影是给接口与前端用的，
    它们不该为了一个字段去 import session 的模型（也不该知道 model_copy 怎么用）。

    折叠规则与 `session.goal.fold_goal` 同源，这里只是把它序列化一次。
    两处重复了那三行循环，但换来的是"投影不依赖服务层"——服务层要写日志，
    投影只读日志，合成一个会让只读视图拥有写入能力。
    """
    current: dict[str, Any] | None = None
    for event in events:
        if event.type is not SessionEventType.GOAL_CHANGE:
            continue
        if event.data.get("operation") == "clear":
            current = None
            continue
        raw = event.data.get("goal")
        if isinstance(raw, dict):
            current = dict(raw)
    return current
