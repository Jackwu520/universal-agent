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

# 终态集合：只有终态任务才允许补偿通知。非终态任务（pending/active/paused/blocked）
# 在服务重启后可能只是"尚未跑完"，绝不能被误发失败通知。
TERMINAL_TASK_STATUSES: frozenset[str] = frozenset({"completed", "cancelled", "archived"})

# 用户已读是独立事实：后续送达确认/重复事件/恢复回写不得降级回 submitted/delivered。
_READ_PROTECTED_PHASES: frozenset[str] = frozenset({"submitted", "delivered", "none"})


def _status_value(task: Any) -> str:
    return str(getattr(task, "status", "")).strip().lower().removeprefix("unifiedtaskstatus.")


def _dedupe_version(key: str) -> int | None:
    """从 dedupe_key 解析要求版本（FIX-06：与生成端 `d=` 前缀语义对齐）。

    生成端（NotificationService.emit）把版本/事件序号/渠道以 `|` 拼进
    discriminator，再由 build_dedupe_key 冠以 `d=` 前缀，因此实际键形是
    `...|d=v{N}|seq{M}|ch{...}`；带自定义 discriminator 的版本键形是
    `...|d={custom}|v{N}|seq{M}|ch{...}`。这里只认 writer 的结构化指纹
    （`v{N}` 段后紧跟 `seq{数字}` 段），不做自由文本版本嗅探——业务字符串里
    偶然出现的 `v1` 不会被当成版本。旧产出方的键没有版本段 → 返回 None，
    与 requirements_version=None 的任务对应（emit 时两者都不追加版本段）。
    """
    parts = key.split("|")
    for i, part in enumerate(parts):
        payload = part[2:] if part.startswith("d=") else part
        if not payload.startswith("v") or not payload[1:].isdigit():
            continue
        nxt = parts[i + 1] if i + 1 < len(parts) else ""
        if nxt.startswith("seq") and nxt[3:].isdigit():
            return int(payload[1:])
    return None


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
        if str(task.notify_state or "").lower() == "read" and state in _READ_PROTECTED_PHASES:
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
    的窄窗口。匹配按任务书要求落实四个维度：

    - **目标任务与稳定业务身份**：仅按 `task.id` 精确取该任务的通知；
    - **业务类型**：只认与本任务终态语义一致的类型（completed → TASK_COMPLETED，
      其余终态 → TASK_FAILED），进行中/审批类通知不算"已通知"；
    - **要求版本**：dedupe_key 的 `v{N}` 段必须等于任务当前
      `requirements_version`——用户改要求后，旧版本通知不豁免当前版本的补偿；
    - **用户已读**：回写 notify_state 前与 sink 相同的已读保护，恢复路径
      不得绕过。

    非 terminal 任务一律跳过，不发任何通知（这是独立修复：旧逻辑只区分
    completed 与"其余"，会把重启时仍在运行的任务误标为失败）。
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
        status = _status_value(task)
        if status not in TERMINAL_TASK_STATUSES:
            stats["skipped"] += 1  # 非终态：宁可漏补，不可误报失败
            continue
        completed = status == "completed"
        target_type = NoticeType.TASK_COMPLETED if completed else NoticeType.TASK_FAILED
        current_version = getattr(task, "requirements_version", None)
        current_version = current_version if isinstance(current_version, int) else None
        # FIX-06：生成端把缺失的要求版本规范化为 `v0` 段（v{version or 0}），
        # 所以「任务无版本 ↔ 通知 v0 段」是同一种业务身份，必须互相认可以避免
        # 同一终态重复补偿；旧产出方完全无版本段的键仍然按 None==None 认可。
        # 旧版本通知（v{N}，N≠当前版本）不豁免当前版本的补偿。
        existing = [
            notice
            for notice in service.list_for_task(task.id)
            if notice.type is target_type
            and (
                _dedupe_version(notice.dedupe_key) == current_version
                or (current_version is None and _dedupe_version(notice.dedupe_key) == 0)
            )
        ]
        if existing:
            latest = existing[-1]
            _set_notify_state(
                tasks, task, notify_phase_from_notification(latest), "notify recovery reconcile"
            )
            stats["skipped"] += 1
            continue
        note = await emit_task_notice(
            service,
            task_id=task.id,
            session_id=bound,
            type_=target_type,
            title="任务完成" if completed else "任务状态更新",
            body=(task.verification.reason if task.verification else "任务通知恢复"),
            requirements_version=task.requirements_version,
            # 与 task/rounds.py::finalize_task_terminal 的稳定终态去重键对齐：
            # 不能用会随 notify_state 等后续写入变化的 task.revision。
            event_seq=0,
        )
        if note is None:
            stats["skipped"] += 1
            continue
        _set_notify_state(tasks, task, notify_phase_from_notification(note), "notify recovery")
        stats["reconciled"] += 1
    return stats


def _set_notify_state(tasks: Any, task: Any, state: str, reason: str) -> None:
    """回写 notify_state，带与 mirror sink 一致的已读保护。

    恢复路径此前直接调用 `tasks.set_notify_state`，绕过了 sink 的已读
    保护，会用过期通知的相位把"用户已读"覆盖回去——独立修复点。
    """
    if (
        str(getattr(task, "notify_state", "") or "").lower() == "read"
        and state in _READ_PROTECTED_PHASES
    ):
        return
    tasks.set_notify_state(task.id, state, reason=reason)


__all__ = [
    "TERMINAL_TASK_STATUSES",
    "mirror_task_notify_state",
    "recover_task_notifications",
]
