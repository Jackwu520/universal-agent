"""提醒工具：创建 / 列出 / 取消 / 修改主动提醒。

这是 Agent 与 ReminderScheduler 之间的**唯一接口**。工具本身只操作持久化数据，
真正的到点触发在 scheduler 分区的后台任务里——Agent Core 与循环
都不知道提醒调度器的存在。

时间格式：接受 ISO 8601（如 `2026-12-13T09:00:00` 或带时区 `+08:00`）。
不带时区时按**本机时区**解释——用户说"明天上午9点"指的是他的墙上时间，不是 UTC。
模型负责把自然语言换算成具体时刻再填入参数。

安全：这些工具会写 `data_dir/reminders.json`，所以危险等级是 WRITE——
`readonly` / `deny` 档位下会被现有 ToolExecutor 拦下，走正常权限链。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from universal_agent.scheduler.reminders import (
    Reminder,
    ReminderKind,
    ReminderScheduler,
)
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

_ISO_HINT = "ISO 8601，如 2026-12-13T09:00:00（不带时区按本机时区）或 2026-12-13T09:00:00+08:00"


class ReminderCreateArgs(BaseModel):
    text: str = Field(description="提醒内容，一句话说清要提醒什么")
    due_at: str = Field(description=f"触发时间，{_ISO_HINT}")
    kind: Literal["once", "recurring"] = Field(
        default="once",
        description="once=一次性；recurring=周期性。周期性必须给 interval_minutes。",
    )
    interval_minutes: int | None = Field(
        default=None,
        description="周期提醒的重复间隔（分钟）；一次性提醒不要填。",
    )


class ReminderListArgs(BaseModel):
    include_done: bool = Field(default=False, description="是否包含已完成的一次性提醒")


class ReminderCancelArgs(BaseModel):
    reminder_id: str = Field(description="要取消的提醒 id，来自 reminder_list 的输出")


class ReminderUpdateArgs(BaseModel):
    reminder_id: str = Field(description="要修改的提醒 id，来自 reminder_list 的输出")
    text: str | None = Field(default=None, description="新的提醒内容；不改就省略")
    due_at: str | None = Field(default=None, description=f"新的触发时间；{_ISO_HINT}")


def _parse_time(value: str) -> datetime:
    """解析 ISO 时间；不带时区时按本机时区，转成 UTC 存储。"""
    raw = value.strip()
    if not raw:
        raise ValueError("时间不能为空")
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"时间格式不对（需要 {_ISO_HINT}）：{value!r}") from exc
    if parsed.tzinfo is None:
        local_tz = datetime.now().astimezone().tzinfo or UTC
        parsed = parsed.replace(tzinfo=local_tz)
    return parsed.astimezone(UTC)


def _scheduler(ctx: ToolContext) -> ReminderScheduler:
    """从服务袋取调度器。取不到说明装配层没挂——明确报错，不静默失败。"""
    return ctx.require("reminders", ReminderScheduler)


def _fmt(reminder: Reminder) -> str:
    due_local = reminder.due_at.astimezone()
    when = due_local.strftime("%Y-%m-%d %H:%M")
    label = "周期" if reminder.kind is ReminderKind.RECURRING else "一次性"
    extra = f"，每 {int(reminder.interval.total_seconds() // 60)} 分钟" if reminder.interval else ""
    flag = "（已完成）" if reminder.done else ""
    return f"[{reminder.id}] {when} {label}{extra}：{reminder.text}{flag}"


def _payload(reminder: Reminder) -> dict[str, Any]:
    return reminder.model_dump(mode="json")


def build_reminder_tools(scheduler: ReminderScheduler) -> list[ToolDefinition]:
    """装配提醒工具。scheduler 由组合根注入，工具与调度共用同一份持久化。"""

    async def reminder_create(ctx: ToolContext, args: ReminderCreateArgs) -> ToolOutcome:
        _scheduler(ctx)  # 确保装配存在
        try:
            due = _parse_time(args.due_at)
        except ValueError as exc:
            return ToolOutcome(content=str(exc), is_error=True)
        kind_raw = args.kind.strip().lower()
        if kind_raw not in ("once", "recurring"):
            return ToolOutcome(content="kind 只能是 once 或 recurring", is_error=True)
        kind = ReminderKind.ONCE if kind_raw == "once" else ReminderKind.RECURRING
        interval: timedelta | None = None
        if kind is ReminderKind.RECURRING:
            if not args.interval_minutes or args.interval_minutes <= 0:
                return ToolOutcome(content="周期提醒必须提供正整数 interval_minutes", is_error=True)
            interval = timedelta(minutes=args.interval_minutes)
        store = scheduler.store
        # 记下发起会话：到点触发时据此把「提醒已触发」写回该会话，下一轮对话与
        # 历史回看都能看到；会话不存在/已删除时只是不写注记，不影响提醒本身。
        session_id = ctx.session_id if isinstance(ctx.session_id, str) else None
        try:
            reminder = await asyncio.to_thread(
                store.create,
                args.text,
                due_at=due,
                kind=kind,
                interval=interval,
                session_id=session_id,
            )
        except ValueError as exc:
            return ToolOutcome(content=str(exc), is_error=True)
        return ToolOutcome(
            content=f"已创建提醒：{_fmt(reminder)}", value={"reminder": _payload(reminder)}
        )

    async def reminder_list(ctx: ToolContext, args: ReminderListArgs) -> ToolOutcome:
        _scheduler(ctx)
        items = await asyncio.to_thread(scheduler.store.all, include_done=args.include_done)
        if not items:
            return ToolOutcome(content="（没有待触发的提醒）", value={"count": 0})
        body = "\n".join(_fmt(r) for r in items)
        return ToolOutcome(
            content=f"共 {len(items)} 条提醒：\n{body}",
            value={"count": len(items), "reminders": [_payload(r) for r in items]},
        )

    async def reminder_cancel(ctx: ToolContext, args: ReminderCancelArgs) -> ToolOutcome:
        _scheduler(ctx)
        removed = await asyncio.to_thread(scheduler.store.cancel, args.reminder_id)
        if not removed:
            return ToolOutcome(
                content=f"没有找到提醒 {args.reminder_id}（可能已取消或已完成）",
                is_error=True,
            )
        return ToolOutcome(content=f"已取消提醒 {args.reminder_id}", value={"cancelled": True})

    async def reminder_update(ctx: ToolContext, args: ReminderUpdateArgs) -> ToolOutcome:
        _scheduler(ctx)
        changes: dict[str, Any] = {}
        try:
            if args.text is not None:
                changes["text"] = args.text
            if args.due_at is not None:
                changes["due_at"] = _parse_time(args.due_at)
        except ValueError as exc:
            return ToolOutcome(content=str(exc), is_error=True)
        if not changes:
            return ToolOutcome(content="没有提供要修改的字段", is_error=True)
        try:
            updated = await asyncio.to_thread(scheduler.store.update, args.reminder_id, **changes)
        except KeyError:
            return ToolOutcome(content=f"没有找到提醒 {args.reminder_id}", is_error=True)
        return ToolOutcome(
            content=f"已修改提醒：{_fmt(updated)}", value={"reminder": _payload(updated)}
        )

    return [
        ToolDefinition(
            name="reminder_create",
            description=(
                "创建一个主动提醒：到点后无需用户再发消息，Agent 会主动通知用户。"
                "用户说「明天9点提醒我开会」「每周一10点检查进度」时用这个。"
                "时间必须换算成具体时刻填入 due_at（ISO 8601）；"
                "周期性提醒用 kind=recurring 并给出 interval_minutes。"
            ),
            args_model=ReminderCreateArgs,
            handler=reminder_create,
            danger=DangerLevel.WRITE,
            timeout_s=10.0,
        ),
        ToolDefinition(
            name="reminder_list",
            description=(
                "列出已创建的提醒（默认只列未完成的）。用户问「有哪些提醒」"
                "「列出未完成的提醒」时用。"
            ),
            args_model=ReminderListArgs,
            handler=reminder_list,
            danger=DangerLevel.READ,
            timeout_s=10.0,
        ),
        ToolDefinition(
            name="reminder_cancel",
            description=(
                "取消一个提醒。用户说「取消刚才那个提醒」时用；"
                "需要先从 reminder_list 拿到 reminder_id。"
            ),
            args_model=ReminderCancelArgs,
            handler=reminder_cancel,
            danger=DangerLevel.WRITE,
            timeout_s=10.0,
        ),
        ToolDefinition(
            name="reminder_update",
            description="修改提醒的内容或触发时间。用户说「把提醒改到10点」时用。",
            args_model=ReminderUpdateArgs,
            handler=reminder_update,
            danger=DangerLevel.WRITE,
            timeout_s=10.0,
        ),
    ]


__all__ = [
    "ReminderCancelArgs",
    "ReminderCreateArgs",
    "ReminderListArgs",
    "ReminderUpdateArgs",
    "build_reminder_tools",
]
