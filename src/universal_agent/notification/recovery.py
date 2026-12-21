"""通知态回写与任务通知补偿。

边界：通知状态由 Notification 域负责；任务业务状态由 Task 域负责，二者只通过
注入的公共接口（`tasks.get` / `tasks.set_notify_state` / `tasks.list_tasks`）传递
结果。本模块不直接读写其他域的存储，也不改变任务业务完成状态。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from universal_agent.notification.adapters import emit_task_notice
from universal_agent.notification.contracts import NoticeType
from universal_agent.notification.service import NotificationService, notify_phase_from_notification


def mirror_task_notify_state(tasks: Any) -> Callable[[str, str, str], None]:
    """生成通知态回写槽，注册到 NotificationService.register_notify_state_sink。

    只写 notify_state，绝不触碰任务业务状态；终态任务仍需按显式 task_id 可见，
    因此这里用 `get(task_id)` 而不是 `current_for_session()`。
    """

    def sink(task_id: str, state: str, reason: str = "") -> None:
        task = tasks.get(task_id)
        if task is None:
            return
        # 用户已读是独立事实：后续送达确认/重复事件不得降级回 submitted/delivered。
        if str(task.notify_state or "").lower() == "read" and state in (
            "submitted",
            "delivered",
            "none",
        ):
            return
        tasks.set_notify_state(task_id, state, reason=reason)

    return sink


async def recover_task_notifications(
    service: NotificationService,
    tasks: Any,
    *,
    session_id: str | None = None,
) -> dict[str, int]:
    """启动补偿：notify_state 停在未完成相位的终态任务只补通知，不重跑业务。

    重投由 NotificationService.recover() / process_retries() 负责（application.py
    启动时已调用，本函数不重复投递）；这里只覆盖「任务已终态、通知记录缺失」
    的窄窗口。稳定 task_id + 版本 + 事件 seq + 渠道去重保证不产生第二条。
    """
    pending = frozenset({"submitted", "sent", "pending", "failed", "delivery_unknown"})
    stats = {"reconciled": 0, "skipped": 0}
    for task in tasks.list_tasks():
        phase = str(getattr(task, "notify_state", "") or "").strip().lower()
        if phase not in pending:
            continue
        bound = task.links.primary_session_id
        if session_id is not None and bound != session_id:
            continue
        completed = str(getattr(task.status, "value", task.status)) == "completed"
        existing = service.list_for_task(task.id)
        if existing:
            latest = existing[-1]
            tasks.set_notify_state(
                task.id, notify_phase_from_notification(latest), reason="notify recovery reconcile"
            )
            stats["skipped"] += 1
            continue
        note = await emit_task_notice(
            service,
            task_id=task.id,
            session_id=bound,
            type_=NoticeType.TASK_COMPLETED if completed else NoticeType.TASK_FAILED,
            title="任务完成" if completed else "任务状态更新",
            body=(task.verification.reason if task.verification else "任务通知恢复"),
            requirements_version=task.requirements_version,
            event_seq=task.revision,
        )
        if note is None:
            stats["skipped"] += 1
            continue
        tasks.set_notify_state(
            task.id, notify_phase_from_notification(note), reason="notify recovery"
        )
        stats["reconciled"] += 1
    return stats


__all__ = ["mirror_task_notify_state", "recover_task_notifications"]
