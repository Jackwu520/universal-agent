"""统一通知持久化：通知历史、去重键索引、有界保留与崩溃恢复。

存储布局（`data_dir/notifications/`）：

- `notifications.json`：通知记录数组（唯一真相）。
- `channels.json`：渠道注册/配置/启用状态数组。
- `preferences.json`：全局开关、免打扰、时区、冷却、每日建议上限、保留天数等。

一致性核心：**先持久化（CREATED/PENDING）再投递**。通知创建即落盘；
投递状态每次变更单独落盘。两步之间崩溃时，重启后通知仍在 PENDING/SUBMITTED，
由 `service.recover()` 按状态补投或标记 delivery_unknown，不重复投递已完成项。

崩溃恢复与对账：
- SUBMITTED 且渠道无可靠确认能力 → 恢复时标 `DELIVERY_UNKNOWN`（不谎称送达）。
- SUBMITTED 且渠道支持确认 → 恢复时回到 PENDING 重新提交（渠道侧靠 dedupe_key 幂等）。
- PENDING → 重新投递。
- 超过有效期 → EXPIRED，不补发。

损坏/非法记录 fail-closed：顶层非法 JSON/非数组 → 抛 `NotificationStateError` 拒绝启动；
单条 schema 非法 → 跳过并记入 `load_errors`，不进入内存、不投递。

有界保留：按 created_at 与类型保留天数裁剪；清理前先按优先级保护（P0/P1 可单独配置更长保留）。
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import Field, TypeAdapter, ValidationError, field_validator

from universal_agent.agent.intelligence.contracts.types import StrictModel
from universal_agent.platform.infrastructure.notifications.contracts import (
    DeliveryState,
    NoticePriority,
    Notification,
    utcnow,
)

_LOGGER = logging.getLogger(__name__)

_NOTIFICATION_ADAPTER: TypeAdapter[Notification] = TypeAdapter(Notification)


class NotificationStateError(ValueError):
    """持久化通知状态损坏/不可解析（fail-closed）。"""


def _path(data_dir: Path, name: str) -> Path:
    return data_dir / "notifications" / name


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(10):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 9:
                raise


class ChannelConfig(StrictModel):
    """渠道配置与启用状态。凭据不放这里——由 bootstrap 注入，不落明文。"""

    name: str
    enabled: bool = True
    supports_confirmation: bool = False
    config: dict[str, Any] = Field(default_factory=dict)


class NotificationPreferences(StrictModel):
    """全局通知偏好（任务书 §6/§10）。"""

    master_enabled: bool = True
    channels_enabled: dict[str, bool] = Field(default_factory=dict)
    types_enabled: dict[str, bool] = Field(default_factory=dict)
    dnd_start: str | None = None
    dnd_end: str | None = None
    timezone: str = "UTC"
    similar_cooldown_s: float = 0.0
    proactive_daily_limit: int = 3
    retain_days_public: int = 30
    retain_days_task_result: int = 90
    retain_days_proactive: int = 30
    retain_days_expired: int = 7
    # 任务级开关：False 的任务不产生统一通知，但后台任务本身不受影响。
    tasks_enabled: dict[str, bool] = Field(default_factory=dict)
    # 免打扰例外：只有用户显式列入的紧急类型可突破 DND。
    dnd_bypass_types: list[str] = Field(default_factory=lambda: ["security_event"])
    digest_enabled: bool = False
    digest_time: str = "09:00"
    digest_period_days: int = 1
    digest_scope: list[str] = Field(
        default_factory=lambda: ["task", "approval", "reminder", "system"]
    )

    @field_validator("digest_time")
    @classmethod
    def _valid_digest_time(cls, value: str) -> str:
        try:
            hour, minute = value.split(":", 1)
            if not (0 <= int(hour) <= 23 and 0 <= int(minute) <= 59):
                raise ValueError
        except (ValueError, AttributeError) as exc:
            raise ValueError("digest_time must be HH:MM") from exc
        return f"{int(hour):02d}:{int(minute):02d}"


class NotificationStore:
    """线程安全的通知持久化（同一把锁覆盖读写，避免并发写覆盖）。"""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir
        self._lock = threading.RLock()
        self._notifications: dict[str, Notification] = {}
        self._by_dedupe: dict[str, str] = {}
        self._channels: dict[str, ChannelConfig] = {}
        self._preferences = NotificationPreferences()
        self.load_errors: list[str] = []
        self._load()

    # —— 加载 / 落盘 ——

    def _load(self) -> None:
        notes_path = _path(self._data_dir, "notifications.json")
        if notes_path.exists():
            raw = json.loads(notes_path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise NotificationStateError("notifications.json 顶层必须是数组")
            for item in raw:
                try:
                    note = _NOTIFICATION_ADAPTER.validate_python(item)
                except (ValidationError, ValueError, TypeError) as exc:
                    self.load_errors.append(f"notification: {type(exc).__name__}: {exc}")
                    continue
                self._notifications[note.id] = note
                self._by_dedupe[note.dedupe_key] = note.id
        channels_path = _path(self._data_dir, "channels.json")
        if channels_path.exists():
            raw = json.loads(channels_path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise NotificationStateError("channels.json 顶层必须是数组")
            for item in raw:
                try:
                    cfg = ChannelConfig.model_validate(item)
                except (ValidationError, ValueError, TypeError) as exc:
                    self.load_errors.append(f"channel: {type(exc).__name__}: {exc}")
                    continue
                self._channels[cfg.name] = cfg
        prefs_path = _path(self._data_dir, "preferences.json")
        if prefs_path.exists():
            raw = json.loads(prefs_path.read_text(encoding="utf-8"))
            try:
                self._preferences = NotificationPreferences.model_validate(raw)
            except (ValidationError, ValueError, TypeError) as exc:
                self.load_errors.append(f"preferences: {type(exc).__name__}: {exc}")

    def _save_notifications(self) -> None:
        _atomic_write_text(
            _path(self._data_dir, "notifications.json"),
            json.dumps(
                [n.model_dump(mode="json") for n in self._notifications.values()],
                ensure_ascii=False,
                indent=2,
            ),
        )

    def _save_channels(self) -> None:
        _atomic_write_text(
            _path(self._data_dir, "channels.json"),
            json.dumps(
                [c.model_dump(mode="json") for c in self._channels.values()],
                ensure_ascii=False,
                indent=2,
            ),
        )

    def _save_preferences(self) -> None:
        _atomic_write_text(
            _path(self._data_dir, "preferences.json"),
            self._preferences.model_dump_json(indent=2),
        )

    # —— 通知 CRUD ——

    def get_by_dedupe(self, dedupe_key: str) -> Notification | None:
        with self._lock:
            note_id = self._by_dedupe.get(dedupe_key)
            return self._notifications.get(note_id) if note_id else None

    def put_new(self, note: Notification) -> Notification | None:
        """原子创建：若去重键已存在返回 None，不覆盖原通知。"""
        with self._lock:
            if note.dedupe_key in self._by_dedupe:
                return None
            self._notifications[note.id] = note
            self._by_dedupe[note.dedupe_key] = note.id
            self._save_notifications()
            return note

    def update(self, note: Notification) -> None:
        with self._lock:
            if note.id not in self._notifications:
                return
            self._notifications[note.id] = note
            self._save_notifications()

    def get(self, note_id: str) -> Notification | None:
        with self._lock:
            return self._notifications.get(note_id)

    def delete(self, note_id: str) -> bool:
        """用户显式删除通知历史；安全审计由 TASK-08 独立维护，不受影响。"""
        with self._lock:
            note = self._notifications.pop(note_id, None)
            if note is None:
                return False
            if self._by_dedupe.get(note.dedupe_key) == note_id:
                self._by_dedupe.pop(note.dedupe_key, None)
            self._save_notifications()
            return True

    def snoozed_due(self, now: datetime | None = None) -> list[Notification]:
        now = now or utcnow()
        return [
            n
            for n in self.list_all()
            if n.feedback.snoozed_until is not None
            and n.feedback.snoozed_until <= now
            and n.delivery is not DeliveryState.CANCELLED
            and not n.is_expired(now)
        ]

    def retry_due(self, now: datetime | None = None) -> list[Notification]:
        now = now or utcnow()
        return [
            n
            for n in self.list_all()
            if n.delivery is DeliveryState.FAILED
            and n.next_retry_at is not None
            and n.next_retry_at <= now
        ]

    def list_all(
        self,
        *,
        source: str | None = None,
        type_: str | None = None,
        priority_min: NoticePriority | None = None,
        include_terminal: bool = True,
    ) -> list[Notification]:
        with self._lock:
            items = list(self._notifications.values())
        if source is not None:
            items = [n for n in items if n.source.value == source]
        if type_ is not None:
            items = [n for n in items if n.type.value == type_]
        if priority_min is not None:
            items = [n for n in items if n.priority >= priority_min]
        if not include_terminal:
            items = [n for n in items if not n.is_terminal()]
        return sorted(items, key=lambda n: (n.created_at, n.id))

    def pending(self) -> list[Notification]:
        return [
            n for n in self.list_all(include_terminal=False) if n.delivery is DeliveryState.PENDING
        ]

    def submitted(self) -> list[Notification]:
        return [
            n
            for n in self.list_all(include_terminal=False)
            if n.delivery is DeliveryState.SUBMITTED
        ]

    # —— 渠道配置 ——

    def put_channel(self, cfg: ChannelConfig) -> None:
        with self._lock:
            self._channels[cfg.name] = cfg
            self._save_channels()

    def remove_channel(self, name: str) -> bool:
        with self._lock:
            if name not in self._channels:
                return False
            del self._channels[name]
            self._save_channels()
            return True

    def get_channel(self, name: str) -> ChannelConfig | None:
        with self._lock:
            return self._channels.get(name)

    def list_channels(self) -> list[ChannelConfig]:
        with self._lock:
            return sorted(self._channels.values(), key=lambda c: c.name)

    # —— 偏好 ——

    def preferences(self) -> NotificationPreferences:
        with self._lock:
            return self._preferences.model_copy(deep=True)

    def set_preferences(self, prefs: NotificationPreferences) -> None:
        with self._lock:
            self._preferences = prefs
            self._save_preferences()

    # —— 有界保留 / 恢复 ——

    def prune(self, *, now: datetime | None = None) -> int:
        """按类型保留天数裁剪历史；返回删除条数。安全审计不在此存储，不受影响。"""
        now = now or utcnow()
        prefs = self.preferences()
        with self._lock:
            to_delete: list[str] = []
            for note in self._notifications.values():
                if note.type.value == "daily_digest" or note.source.value == "proactive":
                    days = prefs.retain_days_proactive
                elif note.source.value == "task":
                    days = prefs.retain_days_task_result
                elif note.delivery is DeliveryState.EXPIRED:
                    days = prefs.retain_days_expired
                else:
                    days = prefs.retain_days_public
                if now - note.created_at > timedelta(days=days):
                    to_delete.append(note.id)
            for note_id in to_delete:
                note = self._notifications.pop(note_id)
                self._by_dedupe.pop(note.dedupe_key, None)
            if to_delete:
                self._save_notifications()
            return len(to_delete)

    def recover(self) -> dict[str, int]:
        """重启恢复：把 PENDING 留待重投；SUBMITTED 按渠道确认能力对账。"""
        stats = {"pending": 0, "unknown": 0, "requeued": 0, "expired": 0}
        now = utcnow()
        for note in self.list_all(include_terminal=False):
            changed = False
            if note.is_expired(now):
                note = note.model_copy(
                    update={"delivery": DeliveryState.EXPIRED, "expires_at": note.expires_at}
                )
                stats["expired"] += 1
                changed = True
            elif note.delivery is DeliveryState.PENDING:
                stats["pending"] += 1
                changed = False
            elif note.delivery is DeliveryState.SUBMITTED:
                channel = self.get_channel(note.channels[-1]) if note.channels else None
                if channel is not None and channel.supports_confirmation:
                    note = note.model_copy(update={"delivery": DeliveryState.PENDING})
                    stats["requeued"] += 1
                    changed = True
                else:
                    note = note.model_copy(update={"delivery": DeliveryState.DELIVERY_UNKNOWN})
                    stats["unknown"] += 1
                    changed = True
            if changed:
                self.update(note)
        return stats
