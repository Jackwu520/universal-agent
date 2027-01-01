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
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from universal_agent.kernel.clock import parse_iso_utc
from universal_agent.scheduler.contracts import (
    ScheduleDefinition,
    ScheduleKind,
    ScheduleStatus,
    ScheduleTiming,
    ScheduleType,
    TriggerRecord,
    resolve_timezone,
    to_utc,
)
from universal_agent.scheduler.engine import UnifiedScheduler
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


def _parse_time(value: str, tz_name: str | None = None) -> datetime:
    """解析 ISO 时间并转成 UTC；不带时区时按显式时区或本机时区。"""
    raw = (value or "").strip()
    if not raw:
        raise ValueError("时间不能为空")
    naive_tz = resolve_timezone(tz_name) if tz_name else None
    try:
        return parse_iso_utc(raw, naive_timezone=naive_tz)
    except ValueError as exc:
        raise ValueError(f"时间格式不对（需要 {_ISO_HINT}）：{value!r}") from exc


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


# ---------------------------------------------------------------- schedule_*（P2-1）


class ScheduleCreateArgs(BaseModel):
    name: str = Field(min_length=1, max_length=80, description="调度名称（≤80 字）")
    prompt: str = Field(min_length=1, max_length=8192, description="到点后注入目标会话的提示语")
    kind: Literal["once", "interval", "cron"] = Field(
        description="once=一次性；interval=固定间隔；cron=5 字段 cron 表达式"
    )
    at: str | None = Field(default=None, description=f"once 的触发时间；{_ISO_HINT}")
    delay_minutes: int | None = Field(default=None, description="once 的延迟分钟数（与 at 二选一）")
    interval_minutes: int | None = Field(default=None, description="interval 的间隔分钟数（≥1）")
    cron: str | None = Field(default=None, description="cron 的 5 字段表达式：分 时 日 月 周")
    timezone: str | None = Field(
        default=None,
        description="IANA 时区（如 Asia/Shanghai）；cron 省略时按 UTC，at 不带时区时按本机时区",
    )
    session_id: str | None = Field(
        default=None, description="目标会话 id；省略且 new_session=false 时用当前会话"
    )
    new_session: bool = Field(default=False, description="每次触发新开一个会话执行 prompt")
    max_runs: int | None = Field(default=None, description="最多触发次数（可选，≥1）")


class ScheduleListArgs(BaseModel):
    include_inactive: bool = Field(default=False, description="是否包含已暂停/已取消/已完成的调度")


class ScheduleDeleteArgs(BaseModel):
    id: str = Field(min_length=1, description="要删除的调度 id，来自 schedule_list")


class ScheduleToggleArgs(BaseModel):
    id: str = Field(min_length=1, description="要启停的调度 id，来自 schedule_list")
    enabled: bool = Field(description="true=启用（恢复），false=暂停")


def _scheduler_engine(ctx: ToolContext) -> UnifiedScheduler:
    return ctx.require("scheduler", UnifiedScheduler)


async def _execution_root(ctx: ToolContext, target: object) -> str | None:
    # 根与授权由当前真实会话的宿主核实，绝不接受模型参数中的路径或权限标志。
    check = ctx.services.get("schedule_root")
    if not callable(check) or not isinstance(target, str) or not target or not ctx.session_id:
        return None
    root = await check(ctx.session_id, target)
    return root if isinstance(root, str) and root else None


async def _own_schedule(ctx: ToolContext, schedule: ScheduleDefinition) -> bool:
    if (
        schedule.kind is not ScheduleKind.SCHEDULE
        or schedule.payload.get("created_by") != ctx.session_id
    ):
        return False
    root = await _execution_root(ctx, schedule.payload.get("session_id"))
    return root is not None and root == schedule.payload.get("execution_root")


def _fmt_timing(timing: ScheduleTiming) -> str:
    if timing.type is ScheduleType.ONE_SHOT:
        return f"at {timing.run_at.isoformat() if timing.run_at else '?'}"
    if timing.type is ScheduleType.FIXED_INTERVAL:
        every = timing.interval_seconds or 0
        return f"every {int(every) if every == int(every) else every}s from {timing.first_fire_at}"
    if timing.type is ScheduleType.CRON:
        return f"cron {timing.cron}"
    hour, minute = timing.hour or 0, timing.minute or 0
    if timing.type is ScheduleType.WEEKLY:
        days = ",".join(str(d) for d in timing.weekdays)
        return f"weekly [{days}] {hour:02d}:{minute:02d}"
    return f"daily {hour:02d}:{minute:02d}"


def _fmt_schedule(schedule: ScheduleDefinition, last: TriggerRecord | None = None) -> str:
    payload = schedule.payload or {}
    name = str(payload.get("name") or schedule.id)
    prompt = str(payload.get("prompt") or "").replace("\n", " ")[:80]
    next_fire = schedule.next_fire_at.isoformat() if schedule.next_fire_at else "-"
    last_part = f" last={last.status.value}" if last is not None else ""
    return (
        f"[{schedule.id}] {name} [{schedule.status.value}] next={next_fire} "
        f"runs={schedule.fire_count}{last_part} ({_fmt_timing(schedule.timing)}, "
        f"tz={schedule.timezone}) prompt={prompt}"
    )


def build_schedule_tools() -> list[ToolDefinition]:
    """装配定时调度工具（到点向目标会话注入 prompt）；调度器经 ctx.services 注入。"""

    async def schedule_create(ctx: ToolContext, args: ScheduleCreateArgs) -> ToolOutcome:
        scheduler = _scheduler_engine(ctx)
        raw_kind = args.kind.strip().lower()
        if raw_kind not in ("once", "interval", "cron"):
            return ToolOutcome(content="kind 只能是 once、interval 或 cron", is_error=True)
        tz_name = (args.timezone or "").strip() or None
        if tz_name is not None:
            try:
                resolve_timezone(tz_name)
            except ValueError as exc:
                return ToolOutcome(content=f"时区非法：{exc}", is_error=True)
        if args.max_runs is not None and args.max_runs < 1:
            return ToolOutcome(content="max_runs 必须是正整数", is_error=True)
        now = to_utc(scheduler.clock.now())
        timing: ScheduleTiming
        try:
            if raw_kind == "once":
                if (args.at is None) == (args.delay_minutes is None):
                    return ToolOutcome(
                        content="once 需要且只能提供 at 或 delay_minutes 之一", is_error=True
                    )
                if args.delay_minutes is not None:
                    if args.delay_minutes < 0:
                        return ToolOutcome(content="delay_minutes 不能为负", is_error=True)
                    run_at = now + timedelta(minutes=args.delay_minutes)
                else:
                    assert args.at is not None
                    run_at = _parse_time(args.at, tz_name)
                timing = ScheduleTiming(type=ScheduleType.ONE_SHOT, run_at=run_at)
                tz_name = tz_name or "UTC"
            elif raw_kind == "interval":
                if args.interval_minutes is None or args.interval_minutes < 1:
                    return ToolOutcome(
                        content="interval 需要正整数 interval_minutes（≥1）", is_error=True
                    )
                timing = ScheduleTiming(
                    type=ScheduleType.FIXED_INTERVAL,
                    first_fire_at=now + timedelta(minutes=args.interval_minutes),
                    interval_seconds=args.interval_minutes * 60.0,
                )
                tz_name = tz_name or "UTC"
            else:
                if not args.cron or not args.cron.strip():
                    return ToolOutcome(
                        content="cron 需要 5 字段表达式（分 时 日 月 周）", is_error=True
                    )
                timing = ScheduleTiming(type=ScheduleType.CRON, cron=args.cron)
                tz_name = tz_name or "UTC"
        except ValueError as exc:
            return ToolOutcome(content=str(exc), is_error=True)

        session_id = args.session_id or (
            ctx.session_id if isinstance(ctx.session_id, str) and ctx.session_id else None
        )
        if args.new_session and args.session_id is not None:
            return ToolOutcome(content="新建会话与指定目标不能同时使用", is_error=True)
        if not args.prompt.strip() or not args.name.strip():
            return ToolOutcome(content="调度名称和提示词不能为空", is_error=True)
        root = await _execution_root(ctx, session_id)
        if not root:
            return ToolOutcome(
                content="无法确认定时执行宿主或同项目的来源、目标会话", is_error=True
            )
        payload: dict[str, Any] = {
            "execution_root": root,
            "name": args.name.strip(),
            "prompt": args.prompt,
            "new_session": bool(args.new_session),
            "session_id": session_id,
            "max_runs": args.max_runs,
            "created_by": ctx.session_id if isinstance(ctx.session_id, str) else None,
        }
        try:
            schedule = await asyncio.to_thread(
                scheduler.create_schedule,
                kind=ScheduleKind.SCHEDULE,
                timing=timing,
                timezone=tz_name,
                scope="local",
                payload=payload,
            )
        except ValueError as exc:
            return ToolOutcome(content=f"创建调度失败：{exc}", is_error=True)
        next_fire = schedule.next_fire_at.isoformat() if schedule.next_fire_at else "-"
        return ToolOutcome(
            content=f"已创建调度 [{schedule.id}] {args.name.strip()}：下次触发 {next_fire}。写入与执行仍须逐次确认。",
            value={"id": schedule.id, "next_fire_at": next_fire, "status": schedule.status.value},
        )

    async def schedule_list(ctx: ToolContext, args: ScheduleListArgs) -> ToolOutcome:
        scheduler = _scheduler_engine(ctx)
        items = await asyncio.to_thread(
            scheduler.list_schedules,
            kind=ScheduleKind.SCHEDULE,
            include_cancelled=args.include_inactive,
        )
        if not args.include_inactive:
            items = [
                item
                for item in items
                if item.status not in (ScheduleStatus.PAUSED, ScheduleStatus.COMPLETED)
            ]
        items = [item for item in items if await _own_schedule(ctx, item)]
        if not items:
            return ToolOutcome(content="（没有调度任务）", value={"count": 0, "schedules": []})
        last_by_schedule: dict[str, TriggerRecord] = {}
        for item in items:
            if item.last_trigger_id:
                trigger = scheduler.get_trigger(item.last_trigger_id)
                if trigger and trigger.schedule_id == item.id and trigger.payload == item.payload:
                    last_by_schedule[item.id] = trigger
        lines = [_fmt_schedule(item, last_by_schedule.get(item.id)) for item in items]
        return ToolOutcome(
            content=f"共 {len(items)} 条调度：\n" + "\n".join(lines),
            value={
                "count": len(items),
                "schedules": [
                    {
                        "id": item.id,
                        "name": item.payload.get("name", item.id),
                        "status": item.status.value,
                        "next_fire_at": item.next_fire_at.isoformat()
                        if item.next_fire_at
                        else None,
                        "fire_count": item.fire_count,
                        "last_status": last_by_schedule[item.id].status.value
                        if item.id in last_by_schedule
                        else None,
                        "timing": item.timing.model_dump(mode="json"),
                        "timezone": item.timezone,
                    }
                    for item in items
                ],
            },
        )

    async def schedule_delete(ctx: ToolContext, args: ScheduleDeleteArgs) -> ToolOutcome:
        scheduler = _scheduler_engine(ctx)
        schedule = await asyncio.to_thread(scheduler.get_schedule, args.id)
        if schedule is None or not await _own_schedule(ctx, schedule):
            return ToolOutcome(content=f"没有找到调度 {args.id}", is_error=True)
        if schedule.status is ScheduleStatus.CANCELLED:
            return ToolOutcome(content=f"调度 {args.id} 已经删除", value={"deleted": True})
        try:
            await asyncio.to_thread(
                scheduler.cancel_schedule, args.id, expected_version=schedule.version
            )
        except (KeyError, ValueError):
            return ToolOutcome(content="调度已变更，请刷新", is_error=True)
        return ToolOutcome(content=f"已删除调度 {args.id}", value={"deleted": True, "id": args.id})

    async def schedule_toggle(ctx: ToolContext, args: ScheduleToggleArgs) -> ToolOutcome:
        scheduler = _scheduler_engine(ctx)
        schedule = await asyncio.to_thread(scheduler.get_schedule, args.id)
        if schedule is None or not await _own_schedule(ctx, schedule):
            return ToolOutcome(content=f"没有找到调度 {args.id}", is_error=True)
        try:
            if args.enabled:
                if schedule.status is ScheduleStatus.ACTIVE:
                    return ToolOutcome(
                        content=f"调度 {args.id} 已经是启用状态", value={"status": "active"}
                    )
                updated = await asyncio.to_thread(
                    scheduler.resume_schedule, args.id, expected_version=schedule.version
                )
            else:
                if schedule.status is ScheduleStatus.PAUSED:
                    return ToolOutcome(
                        content=f"调度 {args.id} 已经是暂停状态", value={"status": "paused"}
                    )
                updated = await asyncio.to_thread(
                    scheduler.pause_schedule, args.id, expected_version=schedule.version
                )
        except (KeyError, ValueError) as exc:
            return ToolOutcome(content=f"切换调度状态失败：{exc}", is_error=True)
        return ToolOutcome(
            content=f"调度 {args.id} 已{'启用' if args.enabled else '暂停'}（{updated.status.value}）",
            value={"id": args.id, "status": updated.status.value},
        )

    return [
        ToolDefinition(
            name="schedule_create",
            description=(
                "创建定时任务：到点向会话注入 prompt 并自动运行一轮。支持 once（at/delay_minutes）、"
                "interval（interval_minutes）、cron（5 字段：分 时 日 月 周，如 `0 9 * * 1-5`）。"
                "仅当用户明确要求定时/循环执行时才创建，创建前先向用户确认执行内容与频率。"
                "批准创建只允许按计划运行，写入或执行命令仍要逐次批准。"
            ),
            args_model=ScheduleCreateArgs,
            handler=schedule_create,
            always_confirm=True,
            danger=DangerLevel.WRITE,
            category="schedule",
            timeout_s=15.0,
        ),
        ToolDefinition(
            name="schedule_list",
            description="列出定时任务（id、名称、状态、下次触发时间、触发次数、最近一次结果）。",
            args_model=ScheduleListArgs,
            handler=schedule_list,
            danger=DangerLevel.READ,
            category="schedule",
            concurrency_safe=True,
            timeout_s=15.0,
        ),
        ToolDefinition(
            name="schedule_delete",
            description="删除定时任务（需要先经 schedule_list 拿到 id）。",
            args_model=ScheduleDeleteArgs,
            handler=schedule_delete,
            danger=DangerLevel.WRITE,
            category="schedule",
            timeout_s=15.0,
        ),
        ToolDefinition(
            name="schedule_toggle",
            description="启用或暂停定时任务（enabled=true 恢复，false 暂停）。",
            args_model=ScheduleToggleArgs,
            handler=schedule_toggle,
            always_confirm=True,
            danger=DangerLevel.WRITE,
            category="schedule",
            timeout_s=15.0,
        ),
    ]


__all__ = [
    "ReminderCancelArgs",
    "ReminderCreateArgs",
    "ReminderListArgs",
    "ReminderUpdateArgs",
    "ScheduleCreateArgs",
    "ScheduleDeleteArgs",
    "ScheduleListArgs",
    "ScheduleToggleArgs",
    "build_reminder_tools",
    "build_schedule_tools",
]
