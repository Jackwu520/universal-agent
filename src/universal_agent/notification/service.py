"""统一通知服务：生成、持久化、策略判断、可靠投递、状态记录、反馈与恢复。

职责（DEC-007 / 任务书 §4-§11）：
- 生成：把产出方的通知意图转成统一 `Notification`，先持久化再投递。
- 策略：委托 `AttentionPolicy`；尊重产出方已完成的注意力判定，不重复计数。
- 投递：渠道注册制（`NotificationChannel` 协议由调用方注入，本模块不 import interfaces）；
  有限重试 + 退避、渠道异常隔离、幂等去重。
- 状态：严格区分 submitted / delivered / delivery_unknown；渠道不支持确认时不谎称送达。
- 反馈：已读/确认/解决/忽略/稍后提醒，与投递状态独立；动作只记录意图，业务变更回原系统。
- 恢复：重启后 PENDING 重投、SUBMITTED 按渠道确认能力对账、过期不补发。
- 每日汇总：确定性模板为主，复用既有调度器（由外部 tick 触发），默认关闭。

本模块零模型调用；不 import agent、interfaces、security、bootstrap。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from universal_agent.notification.attention import (
    AttentionPolicy,
)
from universal_agent.notification.contracts import (
    DeliveryAttempt,
    DeliveryState,
    NoticeAction,
    NoticePriority,
    NoticeSource,
    NoticeType,
    Notification,
    Sensitivity,
    build_dedupe_key,
    utcnow,
)
from universal_agent.notification.store import (
    ChannelConfig,
    NotificationPreferences,
    NotificationStore,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class DeliveryOutcome:
    """渠道投递结果。confirmed=True 表示渠道给出可靠送达确认。"""

    accepted: bool
    confirmed: bool = False
    detail: str = ""
    error: str | None = None


class NotificationChannel(Protocol):
    """统一渠道契约：渠道适配器实现此协议，由 bootstrap 注册进来。

    第三方渠道只能拿到经过授权和脱敏的必要内容——由 `render_for` 决定展示内容，
    渠道本身不接触内部任务、记忆或管理凭据。
    """

    @property
    def name(self) -> str: ...

    def supports_confirmation(self) -> bool: ...

    async def deliver(self, notification: Notification, content: str) -> DeliveryOutcome: ...


@dataclass(frozen=True)
class NoticeRequest:
    """产出方提交的通知意图。

    attention 字段携带产出方已有判定（status/suppressed reason/cooldown_key 等），
    统一层据此避免重复计数。
    """

    source: NoticeSource
    type: NoticeType
    title: str
    body: str
    priority: NoticePriority = NoticePriority.P2
    task_id: str | None = None
    session_id: str | None = None
    approval_id: str | None = None
    event_id: str | None = None
    discriminator: str | None = None
    sensitivity: Sensitivity = Sensitivity.INTERNAL
    channels: list[str] | None = None
    actions: list[NoticeAction] | None = None
    ttl: timedelta | None = None
    attention: dict[str, Any] | None = None
    # R04：稳定通知去重维度。仅在显式给出时参与 dedupe_key，旧调用方不受影响。
    requirements_version: int | None = None
    event_seq: int | None = None


def notify_phase_from_notification(note: Notification) -> str:
    """把一条通知的投递/反馈状态映射成任务通知四态字符串。

    已读优先（用户反馈是独立事实）；其次可靠送达/失败；其余（含 DELIVERY_UNKNOWN、
    SUBMITTED）统一记为 SUBMITTED——渠道未给出确认时不谎称送达。
    """
    if note.feedback.read:
        return "read"
    if note.delivery is DeliveryState.DELIVERED:
        return "delivered"
    if note.delivery is DeliveryState.FAILED:
        return "failed"
    return "submitted"


def _with_attempt(
    note: Notification,
    attempt: DeliveryAttempt,
    *,
    delivery: DeliveryState | None = None,
) -> Notification:
    """不可变地追加一条投递尝试；给出 `delivery` 时同时推进投递状态。"""
    attempts = [*note.attempts, attempt]
    if delivery is None:
        return note.model_copy(update={"attempts": attempts})
    return note.model_copy(update={"delivery": delivery, "attempts": attempts})


class NotificationService:
    """统一通知服务。

    参数：
        store: 持久化存储。
        channels: 渠道名 → 适配器（运行时注入，不在平台层构造）。
        action_handler: 用户反馈/交互动作回调（签名 (notification, action, payload) -> bool）。
            业务变更由它回原任务/授权/审批系统执行；本服务只记录用户意图。
    """

    def __init__(
        self,
        store: NotificationStore,
        *,
        channels: dict[str, NotificationChannel] | None = None,
        action_handler: Callable[[Notification, NoticeAction, dict[str, Any]], bool] | None = None,
        max_retries: int = 3,
        retry_backoff_s: float = 5.0,
        aggregate_window_s: float = 60.0,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._channels: dict[str, NotificationChannel] = dict(channels or {})
        # PENDING 也可能表示渠道已禁用、尚未投递。只对本进程实际在途的发送互斥。
        self._delivering: set[str] = set()
        self._action_handler = action_handler
        self._max_retries = max_retries
        self._retry_backoff_s = retry_backoff_s
        self._attention = AttentionPolicy(store, aggregate_window_s=aggregate_window_s)
        self._clock = clock or utcnow
        # 可选回写槽：(task_id, notify_state, reason) -> None，由 bootstrap/driver 注册。
        # 平台层不 import runtime：回写目标由调用方注入，异常隔离。
        self._notify_state_sink: Callable[[str, str, str], None] | None = None

    def register_notify_state_sink(self, sink: Callable[[str, str, str], None] | None) -> None:
        """注册/注销通知态回写（签名 (task_id, state, reason) -> None）。"""
        self._notify_state_sink = sink

    def _emit_notify_state(self, note: Notification, reason: str = "") -> None:
        """把通知四态回写到所属任务；没有关联 task_id 或未注册槽时为空操作。"""
        if self._notify_state_sink is None or not note.task_id:
            return
        try:
            self._notify_state_sink(note.task_id, notify_phase_from_notification(note), reason)
        except Exception:  # pragma: no cover - 通知审计旁路
            _LOGGER.warning("notify state sink failed for %s", note.id, exc_info=True)

    # —— 渠道注册 ——

    def register_channel(self, channel: NotificationChannel) -> None:
        cfg = self._store.get_channel(channel.name)
        if cfg is None:
            # fail-closed：未显式标注可信的渠道拿不到敏感正文。
            trusted = bool(getattr(channel, "_trusted", False))
            cfg = ChannelConfig(
                name=channel.name,
                enabled=True,
                supports_confirmation=channel.supports_confirmation(),
                config={"trusted": trusted},
            )
        else:
            cfg = cfg.model_copy(update={"supports_confirmation": channel.supports_confirmation()})
        self._channels[channel.name] = channel
        self._store.put_channel(cfg)

    def enable_channel(self, name: str, enabled: bool) -> bool:
        cfg = self._store.get_channel(name)
        if cfg is None:
            return False
        self._store.put_channel(cfg.model_copy(update={"enabled": enabled}))
        return True

    def list_channels(self) -> list[ChannelConfig]:
        return self._store.list_channels()

    # —— 生成（先持久化后投递） ——

    async def raise_notice(self, request: NoticeRequest) -> Notification | None:
        """生成一条通知。返回 None 表示去重/策略抑制，不产生重复通知。"""
        now = self._clock()
        channels = request.channels or self._default_channels()
        discriminator = request.discriminator
        # R04：稳定 task_id + requirements_version + 事件 seq + 渠道 共同去重。
        # 仅当产出方显式给出版本/seq 时追加，旧产出方的 dedupe_key 完全不变。
        if request.requirements_version is not None or request.event_seq is not None:
            discriminator = "|".join(
                part
                for part in (
                    discriminator,
                    f"v{request.requirements_version or 0}",
                    f"seq{request.event_seq or 0}",
                    f"ch{','.join(sorted(channels))}",
                )
                if part
            )
        dedupe_key = build_dedupe_key(
            request.source,
            request.type,
            task_id=request.task_id,
            session_id=request.session_id,
            approval_id=request.approval_id,
            event_id=request.event_id,
            discriminator=discriminator,
        )
        # 去重：相同 dedupe_key 已存在 → 不重复创建（任务书 §7.2）。
        existing = self._store.get_by_dedupe(dedupe_key)
        if existing is not None:
            # 同一终态事件重复到达时，按已有通知的当前四态回写一次（读状态不重复投递）。
            self._emit_notify_state(existing, "duplicate terminal event")
            return None
        decision = self._attention.decide(
            source=request.source,
            type_=request.type,
            task_id=request.task_id,
            channels=channels,
            priority=request.priority,
            attention=request.attention or {},
            dedupe_key=dedupe_key,
            now=now,
        )
        if not decision.allow:
            if decision.target_id is not None:
                self._aggregate_notice(decision.target_id, request)
            return None
        note = Notification(
            id=f"n_{uuid.uuid4().hex[:20]}",
            source=request.source,
            type=request.type,
            priority=request.priority,
            title=request.title,
            body=request.body,
            task_id=request.task_id,
            session_id=request.session_id,
            approval_id=request.approval_id,
            event_id=request.event_id,
            dedupe_key=dedupe_key,
            created_at=now,
            expires_at=now + request.ttl if request.ttl else None,
            sensitivity=request.sensitivity,
            channels=channels,
            actions=request.actions or [],
            attention=request.attention or {},
            delivery=DeliveryState.PENDING,
        )
        created = self._store.put_new(note)
        if created is None:  # 并发下另一个协程刚创建同 dedupe_key
            return None
        await self._deliver(created)
        result = self._store.get(created.id) or created
        self._emit_notify_state(result, "notice raised")
        return result

    def _default_channels(self) -> list[str]:
        """默认投递渠道：配置中启用、且本进程已注册（可用）的渠道。

        只看配置会把「曾经启用、但本次启动不再注册」的渠道（例如关掉
        `UA_OS_NOTIFY=0` 或换到非 Windows 后遗留的 `desktop`）记成投递目标，
        每条通知都带着一个永远不会尝试的渠道；这里与已注册渠道取交集。
        """
        return [
            c.name for c in self._store.list_channels() if c.enabled and c.name in self._channels
        ]

    def _aggregate_notice(self, note_id: str, request: NoticeRequest) -> None:
        """同类通知聚合：更新原通知计数，不新建、不重复投递。"""
        note = self._store.get(note_id)
        # 同一冷却键不代表同一对象；被抑制通知的标题不能附加到其他对象的历史。
        if note is None or (note.session_id, note.task_id, note.approval_id, note.sensitivity) != (
            request.session_id,
            request.task_id,
            request.approval_id,
            request.sensitivity,
        ):
            return
        count = int(note.attention.get("aggregated_count", note.aggregated_count)) + 1
        attention = dict(note.attention)
        attention["aggregated_count"] = count
        suffix = f"\n[已聚合 {count} 条同类通知，最新：{request.title[:120]}]"
        body = (note.body + suffix)[:8_000]
        self._store.update(
            note.model_copy(
                update={
                    "attention": attention,
                    "aggregated_count": count,
                    "body": body,
                }
            )
        )

    # —— 可靠投递 ——

    async def _deliver(self, note: Notification) -> None:
        if note.id in self._delivering:
            return
        self._delivering.add(note.id)
        try:
            await self._deliver_channels(note)
        finally:
            self._delivering.discard(note.id)

    async def _deliver_channels(self, note: Notification) -> None:
        """向所有目标渠道投递；渠道异常隔离，单个失败不影响其他渠道与主流程。"""
        if note.is_expired(self._clock()):
            self._store.update_delivery(note.model_copy(update={"delivery": DeliveryState.EXPIRED}))
            return
        any_accepted = False
        all_confirmed = True
        last_error: str | None = None
        for channel_name in note.channels:
            cfg = self._store.get_channel(channel_name)
            if cfg is None or not cfg.enabled:
                continue
            channel = self._channels.get(channel_name)
            if channel is None:
                last_error = f"channel not registered: {channel_name}"
                continue
            content = self._render_for(note, channel_name)
            try:
                outcome = await channel.deliver(note, content)
            except Exception as exc:
                last_error = f"{channel_name}: {type(exc).__name__}: {exc}"
                _LOGGER.warning("notification channel %s failed: %s", channel_name, last_error)
                all_confirmed = False
                # 失败也如实记录 attempt，便于可观测与手动重发。
                note = _with_attempt(
                    note,
                    DeliveryAttempt(
                        channel=channel_name,
                        at=self._clock(),
                        state=DeliveryState.FAILED,
                        error=last_error,
                    ),
                )
                continue
            if outcome.accepted:
                any_accepted = True
            if not outcome.confirmed:
                # 渠道接受但未给出可靠确认 → 不能视为全部确认。
                all_confirmed = False
            if not outcome.accepted:
                last_error = outcome.error or f"{channel_name}: not accepted"
            state = DeliveryState.SUBMITTED
            if outcome.confirmed:
                state = DeliveryState.DELIVERED
            elif not outcome.accepted:
                state = DeliveryState.FAILED
            note = _with_attempt(
                note,
                DeliveryAttempt(
                    channel=channel_name,
                    at=self._clock(),
                    state=state,
                    detail=outcome.detail,
                    error=outcome.error,
                ),
                delivery=state,
            )
        if not any_accepted and last_error:
            retries = note.retry_count + 1
            next_retry_at = None
            if retries <= self._max_retries:
                delay = self._retry_backoff_s * (2 ** (retries - 1))
                next_retry_at = self._clock() + timedelta(seconds=delay)
            note = note.model_copy(
                update={
                    "delivery": DeliveryState.FAILED,
                    "retry_count": retries,
                    "next_retry_at": next_retry_at,
                }
            )
        elif any_accepted and not all_confirmed:
            # 渠道接受了但未全部确认：按渠道能力标注 submitted/unknown。
            if note.channels and all(
                (c := self._store.get_channel(name)) is not None and not c.supports_confirmation
                for name in note.channels
            ):
                note = note.model_copy(update={"delivery": DeliveryState.DELIVERY_UNKNOWN})
        # SUBMITTED 的可靠确认由渠道回调 confirm_delivery() 推进；这里只落已提交状态。
        self._store.update_delivery(note)

    def _render_for(self, note: Notification, channel_name: str) -> str:
        """按敏感等级与渠道可信度生成展示内容；第三方渠道只拿必要摘要。

        渠道可信度由渠道注册时的 config.trusted 决定；不可信渠道对 SENSITIVE 通知
        只给标题与脱敏占位，不含正文、不含关联 id、不含任何凭据。
        """
        cfg = self._store.get_channel(channel_name)
        trusted = bool(cfg and cfg.config.get("trusted", False))
        if note.sensitivity is Sensitivity.SENSITIVE and not trusted:
            return f"[敏感通知已脱敏] {note.title}"
        return f"{note.title}\n{note.body}"

    def confirm_delivery(self, note_id: str, *, channel: str, confirmed: bool = True) -> bool:
        """渠道回调：确认送达或未送达。只推进可靠确认，不改变已读/批准语义。"""
        note = self._store.get(note_id)
        if note is None or note.delivery not in (
            DeliveryState.SUBMITTED,
            DeliveryState.DELIVERY_UNKNOWN,
        ):
            return False
        state = DeliveryState.DELIVERED if confirmed else DeliveryState.DELIVERY_UNKNOWN
        updated = _with_attempt(
            note,
            DeliveryAttempt(
                channel=channel,
                at=self._clock(),
                state=state,
                detail="channel callback",
            ),
            delivery=state,
        )
        self._store.update(updated)
        self._emit_notify_state(updated, "delivery confirmed")
        return True

    async def retry_failed(self, note_id: str) -> bool:
        """手动重发：仅 FAILED 可重发，重置为 PENDING 后投递。"""
        note = self._store.take_retry(note_id)
        if note is None:
            return False
        await self._redeliver(note, "manual retry")
        return True

    async def _redeliver(self, note: Notification, reason: str) -> None:
        await self._deliver(note)
        current = self._store.get(note.id)
        if current is not None:
            self._emit_notify_state(current, reason)

    # —— 恢复 ——

    async def recover(self) -> dict[str, int]:
        """服务重启后恢复：store 对账 + 重投 PENDING + 到期限时/重试。"""
        stats = self._store.recover()
        requeued = 0
        for candidate in self._store.pending():
            if candidate.id in self._delivering:
                continue
            note = self._store.get(candidate.id)
            if note is None or note.delivery is not DeliveryState.PENDING:
                continue
            if note.feedback.snoozed_until is not None:
                # 交给下方到期扫描，不能启动时先发、随后再发，也不能抢跑未来的提醒。
                continue
            await self._redeliver(note, "recover redelivery")
            requeued += 1
        stats["redelivered"] = requeued
        for key, value in (await self.process_retries()).items():
            stats[f"retry_{key}"] = value
        for key, value in (await self.process_snoozes()).items():
            stats[f"snooze_{key}"] = value
        return stats

    async def process_retries(self) -> dict[str, int]:
        """有限重试 + 退避：只处理到期的 FAILED，超过上限的保持 FAILED 等手动重发。"""
        now = self._clock()
        processed = 0
        for candidate in self._store.retry_due(now):
            note = self._store.take_retry(candidate.id, due_at=now, retry_limit=self._max_retries)
            if note is None:
                continue
            await self._redeliver(note, "retry")
            processed += 1
        return {"processed": processed}

    async def process_snoozes(self) -> dict[str, int]:
        """稍后提醒到期后重新投递；已读/确认状态保持不变。"""
        now = self._clock()
        processed = 0
        for candidate in self._store.snoozed_due(now):
            if candidate.id in self._delivering:
                continue
            # 禁用或缺失渠道不算尝试。保留已落盘的到期意图，后续 tick 与重启走同一路径。
            current = self._store.get(candidate.id)
            if current is None or not any(
                name in self._channels and (cfg := self._store.get_channel(name)) and cfg.enabled
                for name in current.channels
            ):
                continue
            note = self._store.take_snooze(candidate.id, now)
            if note is None:
                continue
            await self._deliver(note)
            processed += 1
        return {"processed": processed}

    # —— 用户反馈与交互动作 ——

    def feedback(
        self, note_id: str, action: NoticeAction, payload: dict[str, Any] | None = None
    ) -> bool:
        """记录用户反馈；动作只表达意图，业务变更交给 action_handler 回原系统执行。

        未回应不视为批准：只有 action=OPEN_APPROVAL 且用户在可信入口完成批准时，
        才由 TASK-08 授权系统变更权限；本方法绝不自行提权。
        """
        note = self._store.get(note_id)
        if note is None:
            return False
        now = self._clock()
        fb = note.feedback.model_copy(deep=True)
        if action is NoticeAction.MARK_READ:
            fb.read, fb.read_at = True, now
        elif action is NoticeAction.MARK_UNREAD:
            fb.read, fb.read_at = False, None
        elif action is NoticeAction.DELETE:
            # 删除只移除通知历史；安全审计不可删除，也不在这里触碰。
            self._store.delete(note_id)
            if self._action_handler is not None:
                try:
                    self._action_handler(note, action, payload or {})
                except Exception:
                    _LOGGER.exception("notification action handler failed")
            return True
        elif action is NoticeAction.CONFIRM_RECEIVED:
            fb.confirmed_received, fb.confirmed_at = True, now
        elif action is NoticeAction.DISMISS:
            fb.dismissed = True
        elif action is NoticeAction.ARCHIVE:
            fb.resolved = True
        elif action is NoticeAction.SNOOZE:
            snooze_seconds = float((payload or {}).get("seconds", 300))
            fb.snoozed_until = now + timedelta(seconds=snooze_seconds)
        elif action is NoticeAction.DISABLE_SIMILAR:
            fb.disabled_similar = True
        elif action in (
            NoticeAction.VIEW_TASK,
            NoticeAction.CONTINUE_TASK,
            NoticeAction.OPEN_APPROVAL,
        ):
            fb.responded_at = now
        updated = note.model_copy(update={"feedback": fb})
        self._store.update(updated)
        # 用户已读是独立事实：回写任务 notify_state=read，但不改变投递状态。
        self._emit_notify_state(updated, f"feedback:{action.value}")
        if self._action_handler is not None:
            # 回调失败不影响反馈记录（feedback 已落盘）；由调用方决定是否补偿。
            try:
                self._action_handler(note, action, payload or {})
            except Exception:
                _LOGGER.exception("notification action handler failed")
        return True

    def list_notifications(self, **filters: Any) -> list[Notification]:
        return self._store.list_all(**filters)

    def list_for_task(self, task_id: str) -> list[Notification]:
        """按稳定 task_id 列出通知；重启补偿据此避免重复建记录。"""
        return [note for note in self._store.list_all() if note.task_id == task_id]

    def get_notification(self, note_id: str) -> Notification | None:
        return self._store.get(note_id)

    def preferences(self) -> NotificationPreferences:
        return self._store.preferences()

    def set_preferences(self, prefs: NotificationPreferences) -> None:
        self._store.set_preferences(prefs)

    def prune(self) -> int:
        return self._store.prune(now=self._clock())

    # —— 每日汇总（确定性模板，默认关闭） ——

    def build_digest(self, *, now: datetime | None = None) -> Notification | None:
        """用确定性模板生成每日汇总内容；默认关闭，范围由偏好配置。"""
        now = now or self._clock()
        prefs = self._store.preferences()
        if not prefs.digest_enabled:
            return None
        allowed_sources = set(prefs.digest_scope)
        todays = [
            n
            for n in self._store.list_all()
            if n.created_at.date() == now.date()
            and n.source.value in allowed_sources
            and n.type is not NoticeType.DAILY_DIGEST
        ]
        if not todays:
            return None
        by_type: dict[str, int] = {}
        for n in todays:
            by_type[n.type.value] = by_type.get(n.type.value, 0) + 1
        lines = [f"- {kind}: {count}" for kind, count in sorted(by_type.items())]
        body = "今日通知汇总：\n" + "\n".join(lines)
        return Notification(
            id=f"n_digest_{now.strftime('%Y%m%d')}",
            source=NoticeSource.DIGEST,
            type=NoticeType.DAILY_DIGEST,
            priority=NoticePriority.P3,
            title="每日汇总",
            body=body,
            dedupe_key=build_dedupe_key(
                NoticeSource.DIGEST, NoticeType.DAILY_DIGEST, discriminator=now.strftime("%Y-%m-%d")
            ),
            created_at=now,
            sensitivity=Sensitivity.INTERNAL,
            attention={"status": "emitted", "source": "digest"},
        )

    async def publish_digest(self, *, now: datetime | None = None) -> Notification | None:
        """到点发布汇总并持久化；dedupe_key 含日期，重复 tick 不会重复生成。"""
        now = now or self._clock()
        if not self._digest_due(now):
            return None
        digest = self.build_digest(now=now)
        if digest is None:
            return None
        return await self.raise_notice(
            NoticeRequest(
                source=NoticeSource.DIGEST,
                type=NoticeType.DAILY_DIGEST,
                title=digest.title,
                body=digest.body,
                priority=NoticePriority.P3,
                discriminator=now.strftime("%Y-%m-%d"),
                attention={"status": "emitted", "source": "digest"},
            )
        )

    def _digest_due(self, now: datetime) -> bool:
        prefs = self._store.preferences()
        if not prefs.digest_enabled:
            return False
        try:
            local = now.astimezone(ZoneInfo(prefs.timezone))
        except (ZoneInfoNotFoundError, ValueError):
            local = now.astimezone(ZoneInfo("UTC"))
        if local.strftime("%H:%M") < prefs.digest_time:
            return False
        if prefs.digest_period_days > 1 and local.toordinal() % prefs.digest_period_days != 0:
            return False
        return True

    async def tick(self) -> dict[str, int]:
        """由既有 UnifiedScheduler 周期触发：重试、稍后提醒、汇总与有界保留。"""
        retries = await self.process_retries()
        snoozes = await self.process_snoozes()
        digest = await self.publish_digest()
        return {
            "retries": retries["processed"],
            "snoozes": snoozes["processed"],
            "digest": 1 if digest is not None else 0,
            "pruned": self.prune(),
        }
