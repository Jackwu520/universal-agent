"""Heartbeat 模型工具：检查中提交结论、自主预约下一次检查时间。

分层说明：工具层（RANK 4）不能 import `agent/runtime`（RANK 6），所以这里只通过
`ToolContext.services["heartbeat"]` 与运行时服务交互，接口用结构化 Protocol 描述。
服务层会做权威校验：工具在非心跳检查回合调用会被拒绝（`not_in_heartbeat_check`）；
`heartbeat_schedule` 只能提交「下一次时间 + 原因」，不能改预算/权限/授权引用，
也不能覆盖用户手动设置的调度（`user_schedule_priority`）；`heartbeat_report` 的
`direction` 必须落在用户授权的探索方向内。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.security.policy.permission import DangerLevel

_ISO_HINT = "ISO 8601 带时区，如 2026-12-17T10:00:00+00:00"


@runtime_checkable
class HeartbeatToolSurface(Protocol):
    """工具层看到的最小 Heartbeat 服务面（由 `HeartbeatService` 实现）。"""

    def active_check(self) -> Any: ...

    async def tool_schedule_next(self, *, task_id: str, next_at: datetime, reason: str) -> Any: ...

    def tool_submit_report_fields(
        self,
        *,
        outcome: str,
        summary: str = "",
        suggestion: str | None = None,
        direction: str | None = None,
    ) -> dict[str, Any]: ...


class HeartbeatScheduleArgs(BaseModel):
    # 未知字段直接拒绝：模型不能借调度参数夹带预算/权限/授权引用等字段扩权。
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(description="当前心跳任务的 task_id（与检查上下文的 task_id 必须一致）")
    next_at: str = Field(description=f"下一次检查时间，{_ISO_HINT}")
    reason: str = Field(description="安排这个时间的简短原因（会记录到调度历史）")


class HeartbeatReportArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: str = Field(
        description=(
            "本轮结论，只能是以下四个值之一："
            "continue=继续探索有进展；postpone=暂不处理；"
            "suggest=向用户提出建议；no_action=本轮无需动作。"
            "传其它值会被拒绝并记录，下一次检查会提示你改正。"
        )
    )
    summary: str = Field(default="", description="本轮检查实际看到了什么/做了什么（基于证据）")
    suggestion: str | None = Field(
        default=None, description="给用户的建议（outcome=suggest 时必填更有意义）；不要扩权/扩预算"
    )
    direction: str | None = Field(
        default=None, description="本次行动所属方向，必须与用户授权的探索方向之一一致"
    )


def _parse_time(value: str) -> datetime:
    raw = (value or "").strip()
    if not raw:
        raise ValueError("next_at 不能为空")
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"时间格式不对（需要 {_ISO_HINT}）：{value!r}") from exc
    if parsed.tzinfo is None:
        local_tz = datetime.now().astimezone().tzinfo or UTC
        parsed = parsed.replace(tzinfo=local_tz)
    return parsed.astimezone(UTC)


def _surface(ctx: ToolContext) -> HeartbeatToolSurface:
    # 服务层实体位于更高分层（agent/runtime），工具层不能 import 其具体类；
    # 用小写协议做结构化校验，缺失时明确拒绝而不是抛 AttributeError。
    value = ctx.services.get("heartbeat")
    if not isinstance(value, HeartbeatToolSurface):
        raise LookupError("service 'heartbeat' is not available")
    return value


def _error(code: str, message: str) -> ToolOutcome:
    return ToolOutcome(
        content=f"心跳工具调用被拒绝（{code}）：{message}",
        is_error=True,
        code=code,
        value={"error": code},
    )


def build_heartbeat_tools() -> list[ToolDefinition]:
    """构建心跳检查工具集（由装配层注册到全局注册表；非检查回合调用会被服务拒绝）。"""

    async def heartbeat_schedule(ctx: ToolContext, args: HeartbeatScheduleArgs) -> ToolOutcome:
        service = _surface(ctx)
        try:
            next_at = _parse_time(args.next_at)
        except ValueError as exc:
            return _error("invalid_next_check_at", str(exc))
        try:
            task = await service.tool_schedule_next(
                task_id=args.task_id, next_at=next_at, reason=args.reason
            )
        except ValueError as exc:
            code = getattr(exc, "code", "heartbeat_schedule_rejected")
            return _error(str(code), str(exc))
        next_iso = next_at.isoformat()
        return ToolOutcome(
            content=f"已约定下一次检查时间：{next_iso}（任务 {args.task_id}）",
            value={
                "task_id": getattr(task, "task_id", args.task_id),
                "next_check_at": next_iso,
                "schedule_owner": "agent",
                "reason": args.reason[:500],
            },
        )

    async def heartbeat_report(ctx: ToolContext, args: HeartbeatReportArgs) -> ToolOutcome:
        service = _surface(ctx)
        try:
            result = service.tool_submit_report_fields(
                outcome=args.outcome,
                summary=args.summary,
                suggestion=args.suggestion,
                direction=args.direction,
            )
        except ValueError as exc:
            code = getattr(exc, "code", "heartbeat_report_rejected")
            return _error(str(code), str(exc))
        return ToolOutcome(
            content=(
                f"已记录本轮心跳结论：outcome={result.get('outcome')}"
                f"，summary={str(result.get('summary') or '')[:120]}"
            ),
            value={"report": result},
        )

    return [
        ToolDefinition(
            name="heartbeat_schedule",
            description=(
                "心跳检查专用：Agent 自主预约当前长期任务的下一次检查时间。"
                "只在心跳检查回合内可用，只能安排当前任务、只能给时间与原因；"
                "不能修改预算/权限/授权范围，也不能覆盖用户手动设置的调度时间。"
            ),
            args_model=HeartbeatScheduleArgs,
            handler=heartbeat_schedule,
            danger=DangerLevel.WRITE,
            timeout_s=10.0,
        ),
        ToolDefinition(
            name="heartbeat_report",
            description=(
                "心跳检查专用：提交本轮心跳检查的结论（outcome/summary/suggestion/direction）。"
                "direction 必须属于用户授权的探索方向；不得通过结论扩大目标或预算，"
                "需要新权限/新方向时只提建议由用户决定。"
            ),
            args_model=HeartbeatReportArgs,
            handler=heartbeat_report,
            danger=DangerLevel.WRITE,
            timeout_s=10.0,
        ),
    ]


__all__ = [
    "HeartbeatReportArgs",
    "HeartbeatScheduleArgs",
    "HeartbeatToolSurface",
    "build_heartbeat_tools",
]
