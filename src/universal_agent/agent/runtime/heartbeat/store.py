"""Heartbeat 持久化：任务、检查历史、配置变更、用量与通知门禁。

设计要点：
- 目录 `data_dir/heartbeat/`，每类状态一个 JSON 文件；写入全部走「临时文件 +
  `os.replace`」原子替换（Windows 上对瞬时 `PermissionError` 有界重试），不会写出
  半截文件；
- 损坏文件 **fail-closed**：`load()` 抛出 `HeartbeatStateError`，不静默丢弃历史或
  把损坏状态当作空库继续跑；
- 历史有界保留（每任务与全局），避免长期心跳无限增长占满磁盘；
- 重启恢复：`load()` 把上次进程遗留的 `RUNNING` 检查标为 `INTERRUPTED` 并落盘，
  这样重启后重放同一触发记录时命中既有记录，不会重复调用模型、重复产生副作用。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from universal_agent.kernel.clock import (
    Clock,
    SystemClock,
)
from universal_agent.agent.runtime.heartbeat.contracts import (
    CheckRecord,
    CheckStatus,
    HeartbeatChange,
    HeartbeatTask,
    NotificationGateState,
    TaskUsageState,
)


class HeartbeatStateError(RuntimeError):
    """Heartbeat 持久化状态损坏（fail-closed）。"""


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.01 * (attempt + 1))


class HeartbeatStore:
    """Heartbeat 状态存储。所有公开方法自行保证加载与落盘。"""

    def __init__(
        self,
        root: Path,
        *,
        clock: Clock | None = None,
        max_history: int = 2_000,
        max_history_per_task: int = 50,
        max_changes_per_task: int = 100,
        max_tasks: int = 200,
    ) -> None:
        self._root = Path(root)
        self._clock = clock or SystemClock()
        self._max_history = max(1, int(max_history))
        self._max_history_per_task = max(1, int(max_history_per_task))
        self._max_changes_per_task = max(1, int(max_changes_per_task))
        self._max_tasks = max(1, int(max_tasks))
        self._lock = threading.RLock()
        self._loaded = False
        self._load_errors: list[str] = []
        self._tasks: dict[str, HeartbeatTask] = {}
        self._checks: list[CheckRecord] = []
        self._changes: list[HeartbeatChange] = []
        self._usage: dict[str, TaskUsageState] = {}
        self._gates: dict[str, NotificationGateState] = {}

    # ------------------------------------------------------------ 路径与读写

    @property
    def root(self) -> Path:
        return self._root

    @property
    def load_errors(self) -> tuple[str, ...]:
        return tuple(self._load_errors)

    def _path(self, name: str) -> Path:
        return self._root / name

    def _read_list(self, name: str) -> list[Any]:
        path = self._path(name)
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HeartbeatStateError(f"cannot read heartbeat state {path}: {exc}") from exc
        if not isinstance(raw, list):
            raise HeartbeatStateError(f"heartbeat state {path} must be a JSON array")
        return raw

    def _write_list(self, name: str, items: list[Any]) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        path = self._path(name)
        payload = json.dumps(items, ensure_ascii=False, indent=1, sort_keys=False)
        _atomic_write_text(path, payload)

    @staticmethod
    def _parse_items(raw_items: list[Any], model: type[Any], label: str) -> list[Any]:
        parsed: list[Any] = []
        for index, item in enumerate(raw_items):
            try:
                parsed.append(model.model_validate(item))
            except Exception as exc:
                raise HeartbeatStateError(
                    f"invalid heartbeat {label} entry #{index}: {exc}"
                ) from exc
        return parsed

    def load(self, *, recover_interrupted: bool = False) -> None:
        """加载全部状态；损坏即抛错（fail-closed）。可重复调用。

        `recover_interrupted=True` 只在服务启动恢复（`HeartbeatService.recover`）时使用：
        把上个进程遗留的 `RUNNING` 检查记录标为 `INTERRUPTED`。普通读取/刷新不得开启
        该选项——否则并发期间其他任务读取状态会把仍在执行的检查误标为中断。
        """
        with self._lock:
            self._load_errors = []
            try:
                tasks_raw = self._read_list("tasks.json")
                checks_raw = self._read_list("checks.json")
                changes_raw = self._read_list("changes.json")
                usage_raw = self._read_list("usage.json")
                gate_raw = self._read_list("gate.json")
                tasks = self._parse_items(tasks_raw, HeartbeatTask, "task")
                checks = self._parse_items(checks_raw, CheckRecord, "check")
                changes = self._parse_items(changes_raw, HeartbeatChange, "change")
                usage = self._parse_items(usage_raw, TaskUsageState, "usage")
                gates = self._parse_items(gate_raw, NotificationGateState, "gate")
            except HeartbeatStateError as exc:
                self._load_errors.append(str(exc))
                raise
            now = self._clock.now()
            changed = False
            if recover_interrupted:
                for index, record in enumerate(checks):
                    if record.status is CheckStatus.RUNNING:
                        checks[index] = record.model_copy(
                            update={
                                "status": CheckStatus.INTERRUPTED,
                                "finished_at": now,
                                "detail": record.detail or "interrupted_by_restart",
                                "policy_notes": (*record.policy_notes, "interrupted_on_restart"),
                            }
                        )
                        changed = True
            self._tasks = {task.task_id: task for task in tasks}
            self._checks = checks
            self._changes = changes
            self._usage = {item.task_id: item for item in usage}
            self._gates = {item.task_id: item for item in gates}
            self._loaded = True
            if changed:
                self._write_checks()

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.load()

    def _write_tasks(self) -> None:
        items = [task.model_dump(mode="json") for task in self._tasks.values()]
        self._write_list("tasks.json", items)

    def _write_checks(self) -> None:
        items = [record.model_dump(mode="json") for record in self._checks]
        self._write_list("checks.json", items)

    def _write_changes(self) -> None:
        items = [change.model_dump(mode="json") for change in self._changes]
        self._write_list("changes.json", items)

    def _write_usage(self) -> None:
        items = [item.model_dump(mode="json") for item in self._usage.values()]
        self._write_list("usage.json", items)

    def _write_gates(self) -> None:
        items = [item.model_dump(mode="json") for item in self._gates.values()]
        self._write_list("gate.json", items)

    # ------------------------------------------------------------ 任务

    def list_tasks(self) -> list[HeartbeatTask]:
        with self._lock:
            self._ensure_loaded()
            return sorted(
                self._tasks.values(),
                key=lambda t: (t.created_at, t.task_id),
            )

    def get_task(self, task_id: str) -> HeartbeatTask | None:
        with self._lock:
            self._ensure_loaded()
            return self._tasks.get(task_id)

    def add_task(self, task: HeartbeatTask) -> HeartbeatTask:
        with self._lock:
            self._ensure_loaded()
            if task.task_id in self._tasks:
                raise ValueError(f"heartbeat task {task.task_id!r} already exists")
            if len(self._tasks) >= self._max_tasks:
                raise ValueError("heartbeat task limit reached")
            self._tasks[task.task_id] = task
            self._write_tasks()
            return task

    def put_task(self, task: HeartbeatTask) -> HeartbeatTask:
        with self._lock:
            self._ensure_loaded()
            if task.task_id not in self._tasks:
                raise KeyError(task.task_id)
            self._tasks[task.task_id] = task
            self._write_tasks()
            return task

    # ------------------------------------------------------------ 检查记录

    def list_checks(
        self,
        task_id: str | None = None,
        *,
        limit: int | None = None,
        newest_first: bool = True,
    ) -> list[CheckRecord]:
        with self._lock:
            self._ensure_loaded()
            items = [
                record for record in self._checks if task_id is None or record.task_id == task_id
            ]
            items.sort(key=lambda r: (r.started_at, r.check_id), reverse=newest_first)
            if limit is not None:
                items = items[: max(0, int(limit))]
            return items

    def get_check(self, check_id: str) -> CheckRecord | None:
        with self._lock:
            self._ensure_loaded()
            for record in self._checks:
                if record.check_id == check_id:
                    return record
            return None

    def find_check_for_trigger(self, trigger_id: str) -> CheckRecord | None:
        with self._lock:
            self._ensure_loaded()
            for record in self._checks:
                if record.trigger_id == trigger_id:
                    return record
            return None

    def _prune_checks(self) -> None:
        self._checks.sort(key=lambda r: (r.started_at, r.check_id))
        # 每任务保留最近 N 条
        keep_ids: set[str] = set()
        per_task_count: dict[str, int] = {}
        for record in reversed(self._checks):
            count = per_task_count.get(record.task_id, 0)
            if count < self._max_history_per_task:
                per_task_count[record.task_id] = count + 1
                keep_ids.add(record.check_id)
        kept = [r for r in self._checks if r.check_id in keep_ids]
        if len(kept) > self._max_history:
            kept = kept[-self._max_history :]
        self._checks = kept

    def add_check(self, record: CheckRecord) -> CheckRecord:
        with self._lock:
            self._ensure_loaded()
            self._checks = [r for r in self._checks if r.check_id != record.check_id]
            self._checks.append(record)
            self._prune_checks()
            self._write_checks()
            return record

    def update_check(self, record: CheckRecord) -> CheckRecord:
        with self._lock:
            self._ensure_loaded()
            replaced = False
            for index, existing in enumerate(self._checks):
                if existing.check_id == record.check_id:
                    self._checks[index] = record
                    replaced = True
                    break
            if not replaced:
                self._checks.append(record)
            self._write_checks()
            return record

    # ------------------------------------------------------------ 变更历史

    def list_changes(
        self, task_id: str | None = None, *, limit: int | None = None
    ) -> list[HeartbeatChange]:
        with self._lock:
            self._ensure_loaded()
            items = [
                change for change in self._changes if task_id is None or change.task_id == task_id
            ]
            items.sort(key=lambda c: (c.at, c.change_id), reverse=True)
            if limit is not None:
                items = items[: max(0, int(limit))]
            return items

    def add_change(self, change: HeartbeatChange) -> HeartbeatChange:
        with self._lock:
            self._ensure_loaded()
            self._changes.append(change)
            # 每任务有界保留（保留最近的 N 条）
            per_task: dict[str, list[HeartbeatChange]] = {}
            for item in self._changes:
                per_task.setdefault(item.task_id, []).append(item)
            kept: list[HeartbeatChange] = []
            for items in per_task.values():
                items.sort(key=lambda c: (c.at, c.change_id))
                kept.extend(items[-self._max_changes_per_task :])
            kept.sort(key=lambda c: (c.at, c.change_id))
            self._changes = kept
            self._write_changes()
            return change

    # ------------------------------------------------------------ 用量

    def get_usage(self, task_id: str) -> TaskUsageState:
        with self._lock:
            self._ensure_loaded()
            existing = self._usage.get(task_id)
            if existing is not None:
                return existing
            return TaskUsageState(task_id=task_id)

    def put_usage(self, usage: TaskUsageState) -> TaskUsageState:
        with self._lock:
            self._ensure_loaded()
            self._usage[usage.task_id] = usage
            self._write_usage()
            return usage

    # ------------------------------------------------------------ 通知门禁

    def get_gate(self, task_id: str) -> NotificationGateState:
        with self._lock:
            self._ensure_loaded()
            existing = self._gates.get(task_id)
            if existing is not None:
                return existing
            return NotificationGateState(task_id=task_id)

    def put_gate(self, gate: NotificationGateState) -> NotificationGateState:
        with self._lock:
            self._ensure_loaded()
            self._gates[gate.task_id] = gate
            self._write_gates()
            return gate


__all__ = ["HeartbeatStateError", "HeartbeatStore"]
