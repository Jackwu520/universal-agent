"""进程内计时器（P2-1）：倒计时 / 正计时，不跨重启持久化。

与 `UnifiedScheduler` 的差别：计时器是一次性的、短生命周期的临时计时，
不落盘、不走调度引擎；到点后通过 `on_fire` 回调唤醒发起会话。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, cast
from uuid import uuid4

from pydantic import BaseModel, Field

from universal_agent.kernel.clock import Clock, SystemClock
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome

_LOGGER = logging.getLogger(__name__)

MAX_TIMERS = 50
MAX_SECONDS = 86400


@dataclass(slots=True)
class Timer:
    id: str
    label: str
    mode: str
    seconds: int
    started_at: datetime
    session_id: str | None = None
    task: asyncio.Task[None] | None = None
    stopped: bool = False


class TimerRegistry:
    """进程内计时器表。倒计时到点调用 `on_fire(timer)`；正计时需显式 stop。"""

    def __init__(
        self,
        clock: Clock | None = None,
        *,
        on_fire: Callable[[Timer], None] | None = None,
        max_timers: int = MAX_TIMERS,
    ) -> None:
        self._clock = clock or SystemClock()
        self._on_fire = on_fire
        self._max_timers = max_timers
        self._timers: dict[str, Timer] = {}

    def _snapshot(self, timer: Timer) -> dict[str, JsonValue]:
        now = self._clock.now()
        elapsed = max(0.0, (now - timer.started_at).total_seconds())
        remaining: float | None = None
        if timer.mode == "countdown":
            remaining = max(0.0, timer.seconds - elapsed)
        return {
            "id": timer.id,
            "label": timer.label,
            "mode": timer.mode,
            "seconds": timer.seconds,
            "elapsed_seconds": round(elapsed, 1),
            "remaining_seconds": round(remaining, 1) if remaining is not None else None,
            "started_at": timer.started_at.isoformat(),
            "active": not timer.stopped,
        }

    def start(
        self,
        mode: str,
        seconds: int,
        *,
        label: str = "",
        session_id: str | None = None,
    ) -> dict[str, JsonValue]:
        if mode not in ("countdown", "countup"):
            raise ValueError("mode 只能是 countdown 或 countup")
        if seconds <= 0:
            raise ValueError("seconds 必须为正整数")
        if len(self._timers) >= self._max_timers:
            raise ValueError(f"同时运行的计时器已达上限（{self._max_timers} 个）")
        timer_id = f"tmr_{uuid4().hex[:8]}"
        timer = Timer(
            id=timer_id,
            label=label,
            mode=mode,
            seconds=int(seconds),
            started_at=self._clock.now(),
            session_id=session_id,
        )
        self._timers[timer_id] = timer
        if mode == "countdown":
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                task = loop.create_task(self._run_countdown(timer))
                timer.task = task
                task.add_done_callback(self._cleanup_callback(timer_id))
        return self._snapshot(timer)

    def _cleanup_callback(self, timer_id: str) -> Callable[[asyncio.Future[None]], object]:
        def _done(_task: asyncio.Future[None]) -> None:
            self._timers.pop(timer_id, None)

        return _done

    async def _run_countdown(self, timer: Timer) -> None:
        try:
            await asyncio.sleep(timer.seconds)
        except asyncio.CancelledError:
            raise
        if timer.stopped:
            return
        timer.stopped = True
        callback = self._on_fire
        if callback is None:
            return
        try:
            callback(timer)
        except Exception:  # 回调异常不影响计时器清理
            _LOGGER.exception("timer callback failed: %s", timer.id)

    def list_timers(self) -> list[dict[str, JsonValue]]:
        return [self._snapshot(timer) for timer in self._timers.values()]

    def stop(self, timer_id: str | None = None) -> tuple[int, str]:
        """停止指定计时器；`timer_id` 为空时停止全部。返回 `(停止数量, 状态)`。"""
        if timer_id:
            timer = self._timers.pop(timer_id, None)
            if timer is None:
                return 0, "not_found"
            self._cancel(timer)
            return 1, "stopped"
        if not self._timers:
            return 0, "empty"
        timers = list(self._timers.values())
        self._timers.clear()
        for timer in timers:
            self._cancel(timer)
        return len(timers), "stopped"

    @staticmethod
    def _cancel(timer: Timer) -> None:
        timer.stopped = True
        task = timer.task
        if task is not None and not task.done():
            task.cancel()


class StartTimerArgs(BaseModel):
    mode: Literal["countdown", "countup"] = Field(
        description="countdown=倒计时（到点唤醒会话）；countup=正计时（只记录已过时间）"
    )
    seconds: int = Field(ge=1, le=MAX_SECONDS, description="计时秒数（1–86400）")
    label: str = Field(default="", max_length=60, description="计时器用途标签（≤60 字）")


class StopTimerArgs(BaseModel):
    id: str = Field(default="", description="计时器 id；省略则停止全部计时器")


class TimerListArgs(BaseModel):
    pass


def build_timer_tools() -> list[ToolDefinition]:
    """装配 timer_list / start_timer / stop_timer；计时器经 ctx.services["timers"] 注入。"""

    async def timer_list(ctx: ToolContext, args: TimerListArgs) -> ToolOutcome:
        timers = ctx.require("timers", TimerRegistry)
        items = timers.list_timers()
        if not items:
            return ToolOutcome(content="（没有运行中的计时器）", value={"count": 0, "timers": []})
        lines: list[str] = []
        for item in items:
            label = f" {item['label']}" if item["label"] else ""
            if item["mode"] == "countdown":
                lines.append(f"[{item['id']}] 倒计时{label}：剩余 {item['remaining_seconds']}s")
            else:
                lines.append(f"[{item['id']}] 正计时{label}：已过 {item['elapsed_seconds']}s")
        return ToolOutcome(
            content=f"共 {len(items)} 个计时器：\n" + "\n".join(lines),
            value={"count": len(items), "timers": cast(JsonValue, items)},
        )

    async def start_timer(ctx: ToolContext, args: StartTimerArgs) -> ToolOutcome:
        timers = ctx.require("timers", TimerRegistry)
        session_id = ctx.session_id if isinstance(ctx.session_id, str) else None
        try:
            snapshot = timers.start(
                args.mode, args.seconds, label=args.label.strip(), session_id=session_id
            )
        except ValueError as exc:
            return ToolOutcome(content=str(exc), is_error=True)
        if args.mode == "countdown":
            text = f"已启动倒计时 [{snapshot['id']}] {args.seconds} 秒"
        else:
            text = f"已启动正计时 [{snapshot['id']}]（基准 {args.seconds} 秒）"
        if args.label.strip():
            text += f"：{args.label.strip()}"
        return ToolOutcome(content=text, value={"timer": snapshot})

    async def stop_timer(ctx: ToolContext, args: StopTimerArgs) -> ToolOutcome:
        timers = ctx.require("timers", TimerRegistry)
        timer_id = args.id.strip() or None
        count, status = timers.stop(timer_id)
        if timer_id and status == "not_found":
            return ToolOutcome(content=f"没有找到计时器 {timer_id}", is_error=True)
        if not timer_id and status == "empty":
            return ToolOutcome(content="（没有运行中的计时器）", value={"stopped": 0})
        return ToolOutcome(
            content=f"已停止 {count} 个计时器" if not timer_id else f"已停止计时器 {timer_id}",
            value={"stopped": count},
        )

    return [
        ToolDefinition(
            name="timer_list",
            description="列出当前运行中的计时器（倒计时剩余秒数 / 正计时已过秒数）。",
            args_model=TimerListArgs,
            handler=timer_list,
            danger=DangerLevel.READ,
            category="timer",
            concurrency_safe=True,
            timeout_s=10.0,
        ),
        ToolDefinition(
            name="start_timer",
            description=(
                "启动计时器：mode=countdown 时到点自动唤醒本会话，mode=countup 只记录经过时间。"
                "不跨重启保存。"
            ),
            args_model=StartTimerArgs,
            handler=start_timer,
            danger=DangerLevel.WRITE,
            category="timer",
            timeout_s=10.0,
        ),
        ToolDefinition(
            name="stop_timer",
            description="停止指定计时器；省略 id 时停止全部计时器。",
            args_model=StopTimerArgs,
            handler=stop_timer,
            danger=DangerLevel.WRITE,
            category="timer",
            timeout_s=10.0,
        ),
    ]


__all__ = [
    "MAX_TIMERS",
    "StartTimerArgs",
    "StopTimerArgs",
    "Timer",
    "TimerListArgs",
    "TimerRegistry",
    "build_timer_tools",
]
