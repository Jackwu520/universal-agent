"""统一层注意力策略（TASK-09 §6）。

职责边界（DEC-007）：
- Heartbeat / Proactive 已在产出侧完成 dnd / cooldown / daily_limit / 每日建议上限，
  并把判定结果随通知意图的 `attention` 字段传入。本模块**不重复执行**这些计数，
  只读取 `attention["status"]`（emitted/suppressed/deferred）决定是否放行。
- 本模块只做统一层策略：全局/渠道/任务/类型开关、免打扰例外、同类冷却、
  同类聚合、用户关闭同类、每日主动建议上限（兜底口径）。
- 去重由 store 的稳定 dedupe_key 保证；这里不重复计数。

模型只能建议优先级，不能自行提高安全等级或绕过用户配置：本模块既不修改
priority，也不修改 sensitivity；安全检查由 TASK-08 负责。
"""

from __future__ import annotations

from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from universal_agent.platform.infrastructure.notifications.contracts import (
    DeliveryState,
    NoticePriority,
    NoticeSource,
    NoticeType,
    Notification,
    utcnow,
)
from universal_agent.platform.infrastructure.notifications.store import (
    NotificationStore,
)


class AttentionDecision:
    """放行 / 抑制 / 聚合 三种结果。"""

    def __init__(
        self,
        allow: bool,
        *,
        reason: str = "ok",
        aggregate_with: str | None = None,
        target_id: str | None = None,
        priority: NoticePriority | None = None,
    ) -> None:
        self.allow = allow
        self.reason = reason
        self.aggregate_with = aggregate_with
        self.target_id = target_id
        self.priority = priority


class AttentionPolicy:
    """统一注意力策略：消费产出方判定结果，执行统一层开关/冷却/聚合。"""

    def __init__(self, store: NotificationStore, *, aggregate_window_s: float = 60.0) -> None:
        self._store = store
        self._aggregate_window_s = aggregate_window_s

    def decide(
        self,
        *,
        source: NoticeSource,
        type_: NoticeType,
        task_id: str | None,
        channels: list[str],
        priority: NoticePriority,
        attention: dict[str, Any],
        dedupe_key: str,
        now: datetime | None = None,
    ) -> AttentionDecision:
        now = now or utcnow()
        prefs = self._store.preferences()
        # dedupe_key 由 store 承担，这里保留参数以维持统一调用签名。
        _ = dedupe_key

        # 1) 产出方已经抑制/延迟的通知，统一层尊重，不重复判定。
        produced_status = str(attention.get("status", "emitted"))
        if produced_status in ("suppressed", "deferred"):
            return AttentionDecision(False, reason=f"producer:{produced_status}")

        # 2) 全局 / 类型 / 渠道 / 任务级开关。
        if not prefs.master_enabled:
            return AttentionDecision(False, reason="master_off")
        if prefs.types_enabled.get(type_.value, True) is False:
            return AttentionDecision(False, reason="type_off")
        if channels and all(prefs.channels_enabled.get(c, True) is False for c in channels):
            return AttentionDecision(False, reason="channel_off")
        if task_id is not None and prefs.tasks_enabled.get(task_id, True) is False:
            return AttentionDecision(False, reason="task_off")
        if attention.get("task_enabled") is False:
            return AttentionDecision(False, reason="task_off")

        # 3) 免打扰：只有用户显式列入 dnd_bypass_types 的紧急类型可突破。
        #    产出方对高优先级心跳给出的 dnd_bypassed 标记也按用户配置兜底复核。
        if self._in_dnd(prefs.dnd_start, prefs.dnd_end, prefs.timezone, now):
            bypass = type_.value in prefs.dnd_bypass_types or bool(
                attention.get("dnd_bypass") and type_.value in prefs.dnd_bypass_types
            )
            if not bypass:
                return AttentionDecision(False, reason="dnd")

        # 4) 同类冷却 / 聚合：按 cooldown_key 查最近一条有效通知。
        explicit_cooldown_key = attention.get("cooldown_key")
        cooldown_key = str(explicit_cooldown_key or f"{source.value}:{type_.value}")
        # 只有产出方显式给出 cooldown_key 才做同类聚合；否则不同业务对象（如不同
        # discriminator 的提醒）会被误判为"同类"，影响去重与每日额度语义。
        recent = self._recent_by_cooldown_key(
            cooldown_key, now, explicit=bool(explicit_cooldown_key)
        )
        if recent is not None:
            if recent.feedback.disabled_similar:
                return AttentionDecision(False, reason="similar_disabled")
            elapsed = (now - recent.created_at).total_seconds()
            if prefs.similar_cooldown_s > 0 and elapsed < prefs.similar_cooldown_s:
                return AttentionDecision(
                    False,
                    reason="similar_cooldown",
                    aggregate_with=cooldown_key,
                    target_id=recent.id,
                )
            # P0 紧急通知不聚合，确保每次告警都可见。
            if priority is not NoticePriority.P0 and elapsed < self._aggregate_window_s:
                return AttentionDecision(
                    False,
                    reason="aggregated",
                    aggregate_with=cooldown_key,
                    target_id=recent.id,
                )

        # 5) 每日主动建议上限（统一层兜底，口径与产出侧 daily_suggestion_limit 一致）。
        if type_ is NoticeType.PROACTIVE_SUGGESTION:
            if attention.get("counted_by_producer") is not True:
                today_count = self._proactive_count_today(now)
                if today_count >= prefs.proactive_daily_limit:
                    return AttentionDecision(False, reason="proactive_daily_limit")

        return AttentionDecision(True, reason="ok", priority=priority)

    def _recent_by_cooldown_key(
        self, key: str, now: datetime, *, explicit: bool
    ) -> Notification | None:
        if not explicit:
            return None
        latest: Notification | None = None
        for note in self._store.list_all():
            if note.delivery is DeliveryState.CANCELLED or note.is_expired(now):
                continue
            note_key = str(
                note.attention.get("cooldown_key") or f"{note.source.value}:{note.type.value}"
            )
            if note_key != key:
                continue
            if latest is None or note.created_at > latest.created_at:
                latest = note
        return latest

    def _proactive_count_today(self, now: datetime) -> int:
        today = now.date()
        return sum(
            1
            for note in self._store.list_all()
            if note.type is NoticeType.PROACTIVE_SUGGESTION and note.created_at.date() == today
        )

    @staticmethod
    def _in_dnd(
        start: str | None,
        end: str | None,
        timezone_name: str,
        now: datetime,
    ) -> bool:
        if not start or not end:
            return False
        try:
            local = now.astimezone(ZoneInfo(timezone_name))
        except (ZoneInfoNotFoundError, ValueError):
            local = now.astimezone(ZoneInfo("UTC"))
        try:
            start_hour, start_minute = (int(part) for part in start.split(":", 1))
            end_hour, end_minute = (int(part) for part in end.split(":", 1))
            begin = time(start_hour, start_minute)
            finish = time(end_hour, end_minute)
        except (ValueError, TypeError):
            return False
        current = local.time()
        if begin == finish:
            return True
        if begin < finish:
            return begin <= current < finish
        return current >= begin or current < finish
