"""提醒到点 → 给关联会话写一条触发注记（组合根接线）。

提醒触发链路已有两段：`UnifiedScheduler` 落触发记录并发布 `ReminderNotice`，通知域
把它桥成统一通知（持久化 + 多渠道路由）。本模块订阅同一个 `agent/notice`，在
`ReminderNotice.session_id` 存在时把「提醒已在何时触发、内容是什么」作为内部注记
写回发起该提醒的会话：

- 下一轮对话里模型能看到「提醒确实触发过」，不必像之前那样盲查一圈再道歉；
- 用户回看会话历史也能看到这条记录（前端把 `developer/message(source=reminder)`
  渲染成时间线注记）。

注记用 `developer/message` 而不是 `system/message`：后者是单例覆盖语义（系统提示词
被替换），会破坏上下文；`developer/message` 会折进后续消息序列且被经验子系统排除在
证据之外（`experience/origin.py`），不会被当作「发生过的事」回收。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, cast

from universal_agent.scheduler.contracts import EVENT_NOTICE, ReminderNotice

_LOGGER = logging.getLogger(__name__)

REMINDER_NOTE_SOURCE = "reminder"


def reminder_note_text(notice: ReminderNotice) -> str:
    """生成写回会话的触发注记（人可读、模型可读，时间按本机时区展示）。"""
    planned = notice.scheduled_for.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    fired = notice.fired_at.astimezone().strftime("%H:%M:%S")
    return (
        f"定时提醒已触发：{notice.text}"
        f"（计划 {planned}，实际触发 {fired}，第 {notice.fire_count} 次）"
    )


def install_reminder_session_trace(runtime: Any) -> Callable[[], None]:
    """订阅 runtime.notice_bus 的提醒事件；返回取消订阅函数。

    只处理带 `session_id` 的 `ReminderNotice`；没有来源会话（HTTP 创建/旧数据）
    或会话已不存在的，安静跳过，不影响提醒本身的投递。
    """

    async def trace(payload: Any) -> None:
        if not isinstance(payload, ReminderNotice):
            return
        session_id = payload.session_id
        if not session_id:
            return
        try:
            written = await runtime.note_session(
                session_id, reminder_note_text(payload), source=REMINDER_NOTE_SOURCE
            )
            if not written:
                _LOGGER.info(
                    "reminder %s fired but session %s note was not written",
                    payload.reminder_id,
                    session_id,
                )
        except Exception:
            _LOGGER.exception(
                "failed to write reminder note into session %s (reminder=%s)",
                session_id,
                payload.reminder_id,
            )

    return cast(Callable[[], None], runtime.notice_bus.on(EVENT_NOTICE, trace))


__all__ = [
    "REMINDER_NOTE_SOURCE",
    "install_reminder_session_trace",
    "reminder_note_text",
]
