"""Agent 主动发送通知的工具（P2-1 `notify_send`）。

复用统一通知服务的去重、注意力策略与渠道投递；每次调用带唯一 discriminator，
避免同会话内重复通知被当成重复事件吞掉。
"""

from __future__ import annotations

from uuid import uuid4

from pydantic import BaseModel, Field

from universal_agent.notification.contracts import NoticePriority, NoticeSource, NoticeType
from universal_agent.notification.service import NoticeRequest, NotificationService
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome


class NotifySendArgs(BaseModel):
    title: str = Field(min_length=1, max_length=80, description="通知标题（≤80 字）")
    body: str = Field(min_length=1, max_length=500, description="通知正文（≤500 字）")


def build_notify_tools() -> list[ToolDefinition]:
    """装配 notify_send；通知服务经 ctx.services["notifications"] 注入。"""

    async def notify_send(ctx: ToolContext, args: NotifySendArgs) -> ToolOutcome:
        service = ctx.optional("notifications", NotificationService)
        if service is None:
            return ToolOutcome(
                content="通知服务没有装配，无法发送通知", is_error=True, code="unavailable"
            )
        session_id = ctx.session_id if isinstance(ctx.session_id, str) and ctx.session_id else None
        request = NoticeRequest(
            source=NoticeSource.AGENT,
            type=NoticeType.AGENT_NOTICE,
            title=args.title.strip(),
            body=args.body.strip(),
            priority=NoticePriority.P2,
            session_id=session_id,
            discriminator=f"notify:{uuid4().hex}",
            channels=["inapp"],
            attention={"status": "emitted", "source": "notify_send"},
        )
        note = await service.raise_notice(request)
        if note is None:
            return ToolOutcome(
                content="通知被当前通知策略抑制（如免打扰、类型/渠道关闭或重复），未生成新通知",
                value={"delivered": False, "reason": "suppressed_or_duplicate"},
            )
        return ToolOutcome(
            content=f"已发送通知 [{note.id}]：{note.title}",
            value={"delivered": True, "id": note.id, "delivery": note.delivery.value},
        )

    return [
        ToolDefinition(
            name="notify_send",
            description=(
                "向用户发送一条应用内通知（标题 + 正文）。仅在用户要求通知、或长任务完成需要提醒时使用；"
                "受用户免打扰与通知开关约束。"
            ),
            args_model=NotifySendArgs,
            handler=notify_send,
            danger=DangerLevel.WRITE,
            category="notify",
            timeout_s=15.0,
        )
    ]


__all__ = ["NotifySendArgs", "build_notify_tools"]
