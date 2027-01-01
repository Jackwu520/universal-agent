"""统一任务管理与规划服务：任务书/计划分离、渐进式 DAG、会话与后台接入。

它**不是**第二套 Agent Loop、调度器、任务驱动或记忆系统。本服务只维护一个跨会话的
管理投影，并把权威状态继续留给既有组件：

- 用户目标与验收条件沿用 `GoalAcceptance` / `AcceptanceCondition`；
- 任务工作记忆沿用 `TaskMemory`（会话事件日志），这里只引用其结论，不重写记忆；
- 自动续跑仍由 `PersistentTaskDriver` 与 `UnifiedScheduler` 承载；
- 外部副作用仍走 ToolExecutor + Security，本服务不直接碰工具或设备。

设计上的硬边界：

1. 模型可以改执行计划，不能改任务书原文与权威验收条件；
2. 模型声明完成不等于核验通过，只有 SYSTEM/USER 的核验结论能置 `COMPLETED`；
3. 主动/MODEL 来源的任务没有授权引用时只能停在 PENDING，不产生外部副作用；
4. 进程重启后 RUNNING 步骤标记为"结果未知"，绝不盲目重新执行；
5. 同一 trigger_key 的调度/事件/心跳触发只创建一次任务。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from threading import RLock
from typing import Any

from universal_agent.kernel.clock import (
    Clock,
    SystemClock,
)
from universal_agent.kernel.fs import atomic_write_text
from universal_agent.kernel.goal import (
    AcceptanceCondition,
    AcceptanceKind,
    GoalAcceptance,
)
from universal_agent.kernel.task import (
    DEFAULT_TASK_ROUNDS,
    MAX_ROUND_INCREMENT,
    AutonomyConfig,
    ExecutionEvidence,
    ExecutionPlan,
    PlanMode,
    PlanStep,
    PlanStepStatus,
    RequirementsChangeEntry,
    TaskActor,
    TaskBrief,
    TaskCategory,
    TaskHistoryEntry,
    TaskLinks,
    TaskOperationMode,
    TaskRoundBudget,
    TaskRunState,
    TaskSource,
    TaskVerification,
    UnifiedTask,
    UnifiedTaskStatus,
    narrow_task_operation,
)
from universal_agent.session.events import (
    SessionEvent,
    SessionEventType,
    int_field,
)
from universal_agent.task.scope import normalize_rel
from universal_agent.task.verification import (
    FRESHNESS_UNKNOWN,
    evaluate_acceptance,
    file_sha256_or_none,
    resolve_within,
)

_LOGGER = logging.getLogger(__name__)

TERMINAL = frozenset(
    {
        UnifiedTaskStatus.COMPLETED,
        UnifiedTaskStatus.CANCELLED,
        UnifiedTaskStatus.ARCHIVED,
    }
)

# 常驻内存的任务条数上限（活动 + 最近终态）。超出后最老的终态任务归档到
# `<store>.archive.jsonl`（归档而非删除：`get`/`history` 仍可查历史），再从 `_tasks`
# 移出。非终态任务永不逐出——执行、恢复与取消级联都依赖它们在内存里。
MAX_RESIDENT_TASKS = 256
# 内存里保留的归档任务缓存上限（最近的终态任务，供列表/回写使用）；更老的归档
# 只在 `<store>.archive.jsonl` 里，按任务 ID 仍可回读查询，不常驻内存。
MAX_ARCHIVED_TASKS = 1024
# `_task_events` 是会话事件的内存投影（不落盘，源始终是会话日志，可重新喂入）。
# 限制条目数，避免已结束任务的投影长期占据内存；被淘汰的投影下次喂入即恢复。
MAX_TASK_EVENT_PROJECTIONS = 128

_INTERRUPTED_STEP = "interrupted: result unknown, no blind retry"


def current_step_failure(task: UnifiedTask) -> tuple[PlanStep, bool] | None:
    """当前受阻计划中的失败步骤及是否为重启中断；不复用跨计划的 failures。"""
    if task.status is not UnifiedTaskStatus.BLOCKED or task.plan.invalidated:
        return None
    failed = [s for s in task.plan.steps if s.status is PlanStepStatus.FAILED]
    if not failed:
        return None
    # 失败原因可能由模型填写。只有同一版计划内的系统恢复才支持“结果未知”。
    candidates = {
        s.id: (str(i), s)
        for i, s in enumerate(task.plan.steps)
        if s.status is PlanStepStatus.FAILED and s.failure == _INTERRUPTED_STEP
    }
    legacy_recovery = False
    released: set[str] = set()
    for event in reversed(task.history):
        if not candidates or event.action in ("set_plan", "replan"):
            break
        if event.action == "fail_step":
            candidates.pop(event.detail, None)
        if legacy_recovery and event.actor is TaskActor.SYSTEM:
            # 旧版可从就绪直接进入审批、批准后运行，没有 start_step。不能按冒号
            # 随意截断步骤 ID；与原等待记录完整配对。拒绝后是 pending，不是 failed。
            if event.action == "release_approval":
                released.add(event.detail)
            if event.action == "await_approval":
                matched = [
                    s for _, s in candidates.values() if f"{event.detail}:{s.id}" in released
                ]
                if len(matched) == 1:
                    return matched[0], True
        if event.action == "start_step" and event.detail in candidates:
            _, started = candidates.pop(event.detail)
            if legacy_recovery:
                return started, True
        if event.action == "recover" and event.actor is TaskActor.SYSTEM:
            if not event.detail:
                # 老记录无位置：仅采信明确的启动/审批且未被 fail_step 覆盖的步骤。
                legacy_recovery = True
            elif event.detail.startswith("steps:"):
                positions = set(event.detail.removeprefix("steps:").split(","))
                for position, step in candidates.values():
                    if position in positions:
                        return step, True
    return failed[0], False


def can_pause_task(task: UnifiedTask) -> bool:
    return task.status in (UnifiedTaskStatus.ACTIVE, UnifiedTaskStatus.BLOCKED)


def can_resume_task(task: UnifiedTask) -> bool:
    return (
        task.status is UnifiedTaskStatus.PAUSED
        and not task.dispatch_pending
        and not task.round_budget.exhausted
        and (
            task.source not in (TaskSource.PROACTIVE, TaskSource.MODEL)
            or bool(task.links.authorization_ref)
        )
    )


class TaskNotifyPhase(StrEnum):
    """任务通知四态，写入 `UnifiedTask.notify_state`（该字段是 str，兼容旧数据）。

    SUBMITTED=渠道已接受；DELIVERED=可靠送达；READ=用户已读；FAILED=投递失败。
    NONE/PENDING/SENT 是旧枚举值：读侧一律把 SENT/PENDING 视作 SUBMITTED，旧 JSON
    无需迁移即可继续工作（向后兼容）。
    """

    NONE = "none"
    PENDING = "pending"
    SENT = "sent"
    SUBMITTED = "submitted"
    DELIVERED = "delivered"
    READ = "read"
    FAILED = "failed"

    @classmethod
    def normalize(cls, raw: str | None) -> TaskNotifyPhase:
        """把历史/外部值归一到四态；未知值按 NONE 处理，不抛错。"""
        value = (raw or "").strip().lower()
        if value in (cls.SENT.value, cls.PENDING.value):
            return cls.SUBMITTED
        try:
            return cls(value)
        except ValueError:
            return cls.NONE


class TaskManagementError(ValueError):
    """统一任务的确定性错误；`code` 供 API/工具映射稳定错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _normalize_requirements(brief: TaskBrief, *, version: int, source_seq: int | None) -> str:
    """把用户口径压成可审计的规范化摘要；排序稳定，便于比较版本差异。"""
    payload = {
        "version": version,
        "source_seq": source_seq,
        "objective": brief.objective,
        "requirements": list(brief.requirements),
        "constraints": list(brief.constraints),
        "deliverables": list(brief.deliverables),
        "acceptance": [
            {"kind": condition.kind.value, "path": condition.path, "value": condition.value}
            for condition in brief.acceptance
        ],
    }
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return text[:2_000]


# —— R08：任务书变更提案（候选）——
# 提案只由模型工具写入，永远不直接提升 requirements_version；hash 把提案内容与
# 目标版本/用户事件钉死，确认时任何篡改都会被拒绝。
_PROPOSAL_KEYS = ("objective", "requirements", "constraints", "deliverables", "acceptance")
_CONFIRM_TAG = "CONFIRM:"


def _proposal_canonical(
    task_id: str,
    base_version: int,
    source_event_seq: int,
    patch: Mapping[str, Any],
    reason: str,
    needs_confirm: bool,
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "base_version": base_version,
        "source_event_seq": source_event_seq,
        "patch": {key: patch.get(key) for key in _PROPOSAL_KEYS if key in patch},
        "reason": reason[:200],
        # 必须有 needs_confirm：否则篡改者可把它改成 False 绕过显式确认。
        "needs_confirm": bool(needs_confirm),
    }


def _proposal_digest(canonical: Mapping[str, Any]) -> str:
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _confirm_token_in(reason: str) -> str | None:
    """从 reason 读取显式确认令牌（既有 PATCH 载荷没有独立字段时的载体）。"""
    text = str(reason or "")
    marker = text.rfind(_CONFIRM_TAG)
    if marker < 0:
        return None
    tail = text[marker + len(_CONFIRM_TAG) :].strip()
    return tail.split()[0] if tail else None


def _brief_change_needs_confirm(brief: TaskBrief, patch: Mapping[str, Any], reason: str) -> bool:
    """歧义、削弱验收、删减安全/授权边界的修改必须显式确认。"""
    hedge = ("可能", "也许", "或许", "大概", "maybe", "might", "不确定")
    risk_words = (
        "授权",
        "权限",
        "安全",
        "审批",
        "authorization",
        "permission",
        "security",
        "approval",
    )
    if any(word in str(reason).lower() for word in hedge):
        return True
    if isinstance(patch.get("objective"), str) and not patch["objective"].strip():
        return True
    for key in ("requirements", "constraints"):
        value = patch.get(key)
        if not isinstance(value, (list, tuple)):
            continue
        old = [str(item) for item in getattr(brief, key)]
        new = [str(item) for item in value]
        if len(new) < len(old):
            return True
        if any(any(w in item.lower() for w in risk_words) for item in old) and any(
            item not in old for item in new
        ):
            return True
    # 验收条件权威：任何验收改动都按"需确认"处理，杜绝模型悄悄放宽。
    if patch.get("acceptance") is not None:
        return True
    deliverables = patch.get("deliverables")
    if isinstance(deliverables, (list, tuple)) and len(deliverables) < len(brief.deliverables):
        return True
    return False


def _validate_plan_steps(steps: Sequence[PlanStep], mode: PlanMode) -> tuple[PlanStep, ...]:
    """校验重复 ID、无效引用、环，以及 DIRECT 模式不许偷偷塞多步骤。"""
    result = tuple(steps)
    if mode is PlanMode.DIRECT and len(result) > 1:
        raise TaskManagementError("TASK_INVALID_PLAN", "direct tasks cannot have multiple steps")
    ids = [step.id for step in result]
    if len(ids) != len(set(ids)):
        raise TaskManagementError("TASK_INVALID_PLAN", "duplicate plan step id")
    known = set(ids)
    for step in result:
        for dep in step.depends_on:
            if dep not in known:
                raise TaskManagementError(
                    "TASK_INVALID_PLAN", f"step {step.id!r} depends on unknown step {dep!r}"
                )
            if dep == step.id:
                raise TaskManagementError("TASK_INVALID_PLAN", "self dependency is a cycle")

    visiting: set[str] = set()
    visited: set[str] = set()
    by_id = {step.id: step for step in result}

    def visit(step_id: str) -> None:
        if step_id in visiting:
            raise TaskManagementError("TASK_INVALID_PLAN", f"cycle detected at {step_id!r}")
        if step_id in visited:
            return
        visiting.add(step_id)
        for dep in by_id[step_id].depends_on:
            visit(dep)
        visiting.remove(step_id)
        visited.add(step_id)

    for step_id in ids:
        visit(step_id)
    return result


class UnifiedTaskService:
    """统一任务投影服务。所有写操作先校验再原子落盘，失败不改变内存状态。"""

    def __init__(self, path: Path, *, clock: Clock | None = None) -> None:
        self.path = path
        self._archive_path = path.with_name(path.name + ".archive.jsonl")
        self._clock = clock or SystemClock()
        self._tasks: dict[str, UnifiedTask] = {}
        # 宿主按会话持锁；显式追加与预占另按同一存储串行做版本检查、写入和回滚。
        self._budget_lock = RLock()
        # 已移出常驻表的终态任务（最近 MAX_ARCHIVED_TASKS 条）；更老的由归档文件按需回读。
        self._archived: OrderedDict[str, UnifiedTask] = OrderedDict()
        # 只投影归档中每个会话的一个终态编号，不常驻冷任务对象、不另写索引文件。
        self._archived_bindings: dict[str, str] = {}
        self._archive_index_complete = True
        # 真实控制回调：由 bootstrap 注册，暂停/取消/撤权不只是改记录。
        self._cancel_callbacks: dict[str, Callable[[str, str], None]] = {}
        # 终态登记回调：由 bootstrap 接到授权服务，使排队中的旧调用在 handler 前被拒。
        # 回调签名 (task_id, status, session_id) -> None；异常不得影响任务状态落盘。
        self._terminal_callbacks: list[Callable[[str, str, str | None], None]] = []
        self._revoked_refs: set[str] = set()
        # 本轮执行证据的输入：由装配层从会话日志投影进来（重启后可重新喂入），不落盘。
        self._task_events: dict[str, tuple[SessionEvent, ...]] = {}
        self._load()
        self.recover_interrupted()

    # —— 持久化 ——

    def _load(self) -> None:
        if not self.path.exists():
            if self._archive_path.exists():
                # 不能把丢失主表当作一次全新启动。保留可核对历史，不自动驱动旧 Goal。
                self._archive_index_complete = False
                self._load_archive_cache()
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("task store must be an object")
            revoked = raw.get("revoked_authorization_refs", [])
            if not isinstance(revoked, list) or any(
                not isinstance(ref, str) or not ref for ref in revoked
            ):
                raise ValueError("invalid revoked task authorization refs")
            self._revoked_refs.update(revoked)
            entries: Sequence[Mapping[str, Any]] = raw.get("tasks", [])
            for entry in entries:
                task = UnifiedTask.model_validate(dict(entry))
                self._tasks[task.id] = task
        except (OSError, ValueError, TypeError) as exc:
            raise TaskManagementError(
                "TASK_STORE_CORRUPT", f"cannot load unified task store: {type(exc).__name__}"
            ) from exc
        self._load_archive_cache()
        if len(self._tasks) > MAX_RESIDENT_TASKS and any(
            task.status in TERMINAL for task in self._tasks.values()
        ):
            self._save()

    def _save(self) -> None:
        if not self._archive_index_complete and not self.path.exists():
            raise OSError("primary task store missing with existing archive")
        archived = self._stage_archives()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            # 沿用原撤权集合及主表原子提交，不增加第二套授权或旁路存储。
            "revoked_authorization_refs": sorted(self._revoked_refs),
            "tasks": [
                t.model_dump(mode="json") for t in self._tasks.values() if t.id not in archived
            ],
        }
        atomic_write_text(
            self.path, json.dumps(payload, ensure_ascii=False, indent=2), durable=True
        )
        # 主表写入失败时仍以常驻记录为准，与重启时 _load_archive_cache 的裁决一致。
        for task_id in archived:
            self._task_events.pop(task_id, None)
            self._remember_archived(self._tasks.pop(task_id))

    # —— 归档 / 上限 ——

    def _stage_archives(self) -> list[str]:
        """先追加最老终态的归档快照，主表替换成功后才逐出内存。"""
        excess = len(self._tasks) - MAX_RESIDENT_TASKS
        if excess <= 0:
            return []
        ordered = sorted(
            self._tasks.values(),
            key=lambda task: (task.updated_at or task.created_at or "", task.created_at or ""),
        )
        # 旧入口允许同会话多项未结。不能裁掉后继终态而让之前的任务自动复活。
        active_sessions = {
            task.links.primary_session_id
            for task in self._tasks.values()
            if task.status not in TERMINAL and task.links.primary_session_id
        }
        last_registered = {
            task.links.primary_session_id: task.id
            for task in self._tasks.values()
            if task.links.primary_session_id in active_sessions
        }
        protected = set(last_registered.values())
        archived: list[str] = []
        for task in ordered:
            if len(archived) >= excess:
                break
            if task.status not in TERMINAL or task.id in protected:
                continue
            if not self._archive_task(task):
                continue  # 归档写失败不删内存：宁可暂超上限，也不丢历史记录
            archived.append(task.id)
        return archived

    def _archive_task(self, task: UnifiedTask) -> bool:
        try:
            self._archive_path.parent.mkdir(parents=True, exist_ok=True)
            with self._archive_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(task.model_dump(mode="json"), ensure_ascii=False) + "\n")
            return True
        except OSError as exc:
            _LOGGER.warning(
                "unified task %s: archive append failed (%s); kept resident", task.id, exc
            )
            return False

    def _remember_archived(self, task: UnifiedTask) -> None:
        """把归档任务放进有界内存缓存（LRU：最近访问/写入的放末尾，最老的淘汰）。"""
        if task.status in TERMINAL and task.links.primary_session_id:
            self._archived_bindings[task.links.primary_session_id] = task.id
        self._archived[task.id] = task
        self._archived.move_to_end(task.id)
        while len(self._archived) > MAX_ARCHIVED_TASKS:
            self._archived.popitem(last=False)

    def _archive_rows(
        self, task_id: str | None = None, *, creating: bool = False
    ) -> Iterator[UnifiedTask]:
        """逐行读取；坏行不能遮住其他历史，登记新编号则必须能排除重号。"""
        try:
            with self._archive_path.open("rb") as archive:
                for line in archive:
                    if not line.strip():
                        continue
                    try:
                        entry = json.loads(line.decode("utf-8"))
                        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                            raise ValueError("archive entry without task identity")
                        if task_id is None or entry["id"] == task_id:
                            yield UnifiedTask.model_validate(entry)
                    except (ValueError, TypeError):
                        self._archive_index_complete = False
                        if creating:
                            raise
        except FileNotFoundError:
            if self._archived_bindings:
                self._archive_index_complete = False
                if creating:
                    raise OSError("cannot determine archived task identity") from None
            return
        except (OSError, ValueError, TypeError) as exc:
            self._archive_index_complete = False
            if creating:
                raise OSError("cannot determine archived task identity") from exc
            _LOGGER.warning("unified task archive unreadable (%s)", type(exc).__name__)

    def _load_archive_cache(self) -> None:
        """启动时把归档文件里最近的记录装进有界缓存；同一 ID 靠后的行更新。"""
        for task in self._archive_rows():
            # 归档追加后、主表写入前崩溃的窗口：常驻表优先，不把未提交的行计入绑定。
            if task.id not in self._tasks:
                self._remember_archived(task)

    def _persist_archived(self, task: UnifiedTask) -> None:
        """归档任务的状态变更：追加最新快照到归档（读侧取最新一条）；失败则放回常驻表。"""
        if self._archive_task(task):
            self._remember_archived(task)
            return
        # 追加失败不能静默丢状态：宁可重新放回常驻表（下次保存再尝试裁剪），
        # 也不能让刚写入的通知态/运行态在后续读取里消失。
        self._archived.pop(task.id, None)
        # 归档通知回写失败不是新建，不能让旧终态占据后来创建的任务的位置。
        self._tasks = {task.id: task, **self._tasks}
        self._save()

    def _archived_task(self, task_id: str, *, creating: bool = False) -> UnifiedTask | None:
        """按任务 ID 查归档：先查有界内存缓存，未命中再从归档文件回读最新一条。"""
        cached = self._archived.get(task_id)
        if cached is not None:
            self._archived.move_to_end(task_id)
            return cached
        latest: UnifiedTask | None = None
        for row in self._archive_rows(task_id, creating=creating):
            latest = row
        if latest is not None:
            self._remember_archived(latest)
        return latest

    def _locate(self, task_id: str) -> tuple[UnifiedTask | None, bool]:
        """返回 (任务, 是否常驻)；常驻表未命中时回查归档层（只读查询语义）。"""
        task = self._tasks.get(task_id)
        if task is not None:
            return task, True
        return self._archived_task(task_id), False

    def _now(self) -> str:
        return self._clock.now().isoformat()

    # —— 交付产物基线与本轮执行证据 ——

    @staticmethod
    def _baseline_key(raw_path: str) -> str:
        """把任务书里的相对路径规范成基线键（与 acceptance._baseline_key 一致）。"""
        return normalize_rel(raw_path)

    def _capture_baseline(self, task: UnifiedTask, *, force: bool = False) -> bool:
        """只对 brief.deliverables 与验收条件明确声明的路径采集指纹，绝不扫描工作区。

        已采集过则不覆盖（重启后从任务对象读回，不把"当前存在"误当基线）；
        仅 force（用户 amend 改了交付物/验收条件）时重采并提升 baseline_version。
        FIX-04：基线覆盖 deliverables ∪ acceptance 路径——只覆盖交付物会让
        "验收条件要求本次生成、路径只在 acceptance 里"的场景静默绕过新鲜度核验。
        """
        paths = self._baseline_paths(task)
        if force and not paths:
            # 用户清空了交付产物：旧基线必须作废，不能继续挂在改过的任务上。
            task.task_baseline = None
            task.baseline_version = (task.baseline_version or 0) + 1
            task.baseline_requirements_version = None
            task.baseline_captured_at = self._now()
            return True
        if not paths or (task.task_baseline is not None and not force):
            return False
        workspace = task.links.workspace
        if not workspace:
            return False
        try:
            root = Path(workspace).resolve()
        except OSError:
            return False
        baseline: dict[str, str | None] = {}
        for raw in paths:
            key = self._baseline_key(raw)
            if not key:
                continue
            target = resolve_within(root, key)
            if target is None:  # 越界路径不采集，防跨任务/目录复用
                baseline[key] = None
                continue
            baseline[key] = file_sha256_or_none(target) if target.is_file() else None
        task.task_baseline = baseline
        task.baseline_version = (task.baseline_version or 0) + 1
        task.baseline_requirements_version = task.requirements_version
        task.baseline_captured_at = self._now()
        return True

    def baseline_snapshot_for(self, task_id: str) -> Mapping[str, str | None] | None:
        """从任务对象读回基线；要求版本与基线绑定版本不符时视为作废。"""
        task = self._get(task_id)
        baseline = task.task_baseline
        if baseline is None:
            return None
        if (
            task.baseline_requirements_version is not None
            and task.baseline_requirements_version != task.requirements_version
        ):
            return None
        return dict(baseline)

    def record_session_events(self, task_id: str, events: Sequence[SessionEvent]) -> None:
        """装配层把该任务会话的事件投影进来；只留内存引用，不落盘。

        投影条目有上限（`MAX_TASK_EVENT_PROJECTIONS`）：超出时淘汰最久未喂入的任务
        投影。会话日志才是事件源，被淘汰的投影在下一轮喂入时自然恢复。
        """
        self._task_events.pop(task_id, None)
        self._task_events[task_id] = tuple(events)
        while len(self._task_events) > MAX_TASK_EVENT_PROJECTIONS:
            oldest = next(iter(self._task_events))
            self._task_events.pop(oldest, None)

    def _has_real_user_event(
        self, task_id: str, seq: object, *, proposal: Mapping[str, Any] | None = None
    ) -> bool:
        """确认链校验：seq 必须指向一条真实 USER_MESSAGE 事件，不是模型编的号。"""
        if not isinstance(seq, int) or isinstance(seq, bool):
            return False
        events = self._task_events.get(task_id, ())
        for event in events:
            if event.seq == seq and event.type is SessionEventType.USER_MESSAGE:
                return True
        if events:
            return False
        # 重启后事件尚未装配：提案写入时已按真实事件核验并 hash 绑定，凭绑定继续。
        return (
            proposal is not None
            and bool(proposal.get("source_event_verified"))
            and seq == proposal.get("source_event_seq")
        )

    @staticmethod
    def _declared_target_in_workspace(
        args: Mapping[str, Any],
        declared: Sequence[str],
        key: str,
        root: Path | None,
    ) -> bool:
        """CLOSE-01：只解析工具**明确声明**为资源目标的参数键，经统一工作区解析
        与规范化后与目标键**严格全路径相等**才算命中。

        修复的两个误匹配：
        - 反例一（后缀误匹配）：写 `backup/reports/net.md` 不再命中 `reports/net.md`
          ——移除 endswith，规范化后的完整相对路径必须严格相等；
        - 反例二（正文误命中）：`content` 等非声明键里的路径字符串不再被解析
          ——只查声明键，不遍历全部参数值。

        相对/绝对路径、`..` 与 `./` 别名、符号链接统一走 `resolve()`；
        工作区边界由 `relative_to(root)` 保证；Windows 大小写用 `normcase` 归一。
        """
        if not declared:
            return False
        for name in declared:
            value = args.get(name)
            candidates = value if isinstance(value, (list, tuple)) else (value,)
            for item in candidates:
                if not isinstance(item, str) or not item:
                    continue
                if root is None:
                    # 无工作区链接（不可能采集基线的任务）：退化为规范化字符串
                    # 严格相等，不做任何子串/后缀匹配。
                    candidate = normalize_rel(item)
                    if os.path.normcase(candidate) == os.path.normcase(key):
                        return True
                    continue
                target = resolve_within(root, item)
                if target is None:
                    continue  # 越界/不可解析：不命中（工作区边界）
                if os.path.normcase(target.relative_to(root).as_posix()) == os.path.normcase(key):
                    return True
        return False

    def _workspace_root(self, task: UnifiedTask) -> Path | None:
        raw = task.links.workspace
        if not raw:
            return None
        try:
            return Path(raw).resolve()
        except OSError:
            return None

    @staticmethod
    def _baseline_paths(task: UnifiedTask) -> list[str]:
        """基线覆盖范围：brief.deliverables ∪ 验收条件里的路径（FIX-04）。

        只对 deliverables 采基线时，"验收条件要求本次生成、但路径只出现在
        acceptance 里"的场景会因基线缺键而静默绕过新鲜度核验。
        """
        paths = [p for p in task.brief.deliverables if p]
        for condition in task.brief.acceptance:
            if condition.path and condition.path not in paths:
                paths.append(condition.path)
        return paths

    def execution_evidence_for(self, task_id: str, deliverable_path: str) -> ExecutionEvidence:
        """从工具调用/结果事件投影本轮证据；只有成功结果算数，模型自报不算。

        FIX-02/FIX-04 的证据规则（写在这里防止以后被"顺手"简化掉）：

        - **档位以工具定义声明为准**（tool/call 事件里的 `danger`，装配层落盘时注入），
          不再用工具名字符串猜副作用；旧日志没有 `danger` → 保守返回 UNKNOWN；
        - `read`（或未知档位）的成功调用**永远不证明**文件被重新生成/更新；
        - `exec`/`destructive` 成功只证明命令执行过（EXECUTED），不证明交付产物已生成；
        - 只有 `write` 档位的成功调用才构成 CREATED/UPDATED；
        - **写入目标只按工具声明**（tool/call 事件里的 `target_args`，如 write_file 的
          `["path"]`）解析并经工作区规范化后与目标**严格全路径相等**；声明缺失、
          目标不符（如写到 backup/ 下同名文件）、或路径只出现在正文参数里 → 不算；
        - **必须确认实际执行**：tool/result 事件的 `execution` 状态（pre-execute 改写、
          拒绝、取消等在装配层落盘）必须是 `executed` 且无错误码；旧日志/未知状态
          → 保守不作为写证据，不静默判定成功；
        - **实际执行参数优先**：tool/result 事件里的 `arguments` 是 pre-execute 钩子
          改写后的真实参数，存在时优先于模型原始参数判定写入目标；
        - 证据只认**绑定到本任务**的 turn（`turn_start.task_id == task_id`），
          不复用旧任务/其他任务在同一会话里的工具结果；
        - **调用与结果必须同一轮**：配对键是 `(turn, tool_call_id)` 而不是裸
          `tool_call_id`。cid 在轮次间被 provider 复用/伪造时，旧轮次的成功
          结果不再被错配成新调用的证据（跨轮次匹配修复）；同一轮内 cid 重复
          同样保守排除，空/缺失 id 一律不作为配对键；
        - **结果必须晚于调用**：result.seq > call.seq 严格成立才配对（FIX-05）。
          新日志由 `SessionLog.tool_result` 生产端直接写 turn/step/call_seq 执行
          关联；旧日志沿用配对调用事件的 seq，口径一致。乱序/重放/伪造的结果
          不作为证据；
        - 用户改要求（requirements_source_seq）之前的工具结果不作为新要求的证据。
        """
        key = self._baseline_key(deliverable_path)
        events = self._task_events.get(task_id, ())
        task = self._get(task_id)
        baseline = (task.task_baseline or {}).get(key)
        root = self._workspace_root(task)
        # 事件范围：会话里只要出现过带 task_id 的 turn，就只认本任务的 turn；
        # 全是历史无绑定 turn 的旧日志按旧口径兜底（保守方向不变：档位缺失仍不作为写证据）。
        bound_turns = {
            int_field(event.data, "turn", -1)
            for event in events
            if event.type is SessionEventType.TURN_START and event.data.get("task_id") is not None
        }
        task_turns = {
            int_field(event.data, "turn", -1)
            for event in events
            if event.type is SessionEventType.TURN_START and event.data.get("task_id") == task_id
        }
        # 要求版本边界：最近一次"用户改要求"的消息 seq 之前的工具结果不算数。
        source_seq = (
            task.requirements_source_seq
            if isinstance(task.requirements_source_seq, int)
            and not isinstance(task.requirements_source_seq, bool)
            else -1
        )
        calls: dict[tuple[int, str], tuple[Mapping[str, Any], str | None, Sequence[str], int]] = {}
        cid_turns: dict[str, set[int]] = {}
        conflicted: set[tuple[int, str]] = set()
        for event in events:
            if event.type is not SessionEventType.TOOL_CALL:
                continue
            if event.seq <= source_seq:
                continue
            turn = int_field(event.data, "turn", -1)
            if bound_turns and turn not in task_turns:
                continue
            cid = event.tool_call_id()
            name = event.data.get("name")
            args = event.data.get("arguments")
            if not isinstance(cid, str) or not cid:
                continue  # 空/缺失 id 不作为配对键：空 id 会把任意轮次的调用串在一起
            if isinstance(name, str) and isinstance(args, dict):
                danger = event.data.get("danger")
                declared = event.data.get("target_args")
                pair = (turn, cid)
                if pair in conflicted:
                    continue
                if pair in calls:
                    # 同轮同 cid 出现两次（provider 复用/伪造 id）：配对链不可信，
                    # 保守排除该键，宁可漏证据也不错配证据。
                    del calls[pair]
                    conflicted.add(pair)
                    continue
                calls[pair] = (
                    args,
                    danger if isinstance(danger, str) else None,
                    [d for d in declared if isinstance(d, str)]
                    if isinstance(declared, list)
                    else [],
                    event.seq,
                )
                cid_turns.setdefault(cid, set()).add(turn)
        for event in events:
            if event.type is not SessionEventType.TOOL_RESULT:
                continue
            turn = int_field(event.data, "turn", -1)
            if bound_turns and turn != -1 and turn not in task_turns:
                # 跨轮次匹配修复：带轮次的结果必须落在本任务的轮次内；
                # 缺轮次（-1）的不在这里踢掉，交给下面的唯一性回退保守配对。
                continue
            # ToolResultData 顶层没有 tool_call_id 字段，它嵌在 message 里。
            cid = event.tool_call_id()
            if not isinstance(cid, str) or not cid:
                continue
            pair = (turn, cid)
            if pair not in calls and turn == -1 and len(cid_turns.get(cid, ())) == 1:
                # 结果事件缺 turn 字段（旧日志/部分装配路径）：仅当该 cid 恰好只
                # 对应一个调用时才回退配对——cid 跨轮复用时唯一性不成立，保守不配。
                (only_turn,) = tuple(cid_turns[cid])
                pair = (only_turn, cid)
            if pair not in calls:
                continue
            call_args, danger, declared_targets, call_seq = calls[pair]
            if event.seq <= call_seq:
                # FIX-05：结果序号必须严格晚于其调用序号——乱序/重放/伪造的结果
                # 不作为本轮证据（新日志由生产端直接写 call_seq，旧日志沿用
                # 配对调用事件的 seq，口径一致）。
                continue
            code = event.data.get("code")
            if code is not None and code != "OK":
                continue
            try:
                message = event.message()
            except Exception:
                continue
            if bool(getattr(message, "is_error", False)):
                continue
            # CLOSE-01：必须确认实际进入执行。not_executed/unknown/partial 或旧日志
            # 缺状态 → 不作为本轮生成/更新证据（partial 未成功、unknown 结果未知）。
            execution = event.data.get("execution")
            if execution != "executed":
                continue
            # CLOSE-01：pre-execute 改写后的真实参数（落盘于 tool/result）优先。
            effective = event.data.get("arguments")
            if isinstance(effective, dict):
                call_args = effective
            if not self._declared_target_in_workspace(call_args, declared_targets, key, root):
                continue
            if danger == "write":
                return ExecutionEvidence.CREATED if baseline is None else ExecutionEvidence.UPDATED
            # read/未知档位：不能证明本轮生成（保守未知）。exec/destructive 即便执行
            # 成功也只证明命令跑过，不证明交付产物已生成——acceptance 的新鲜度门
            # 只认 created/updated，这里保持信息性 EXECUTED 供展示。
            if danger is None or danger == "read":
                continue
            return ExecutionEvidence.EXECUTED
        return ExecutionEvidence.UNKNOWN

    def _touch(
        self, task: UnifiedTask, action: str, actor: TaskActor, reason: str = "", detail: str = ""
    ) -> None:
        now = self._now()
        task.updated_at = now
        task.revision += 1
        entry = TaskHistoryEntry(
            action=action, actor=actor, reason=reason, at=now, detail=detail[:2_000]
        )
        task.history = (*task.history, entry)[-200:]

    def _get(self, task_id: str) -> UnifiedTask:
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskManagementError("TASK_NOT_FOUND", f"no task named {task_id!r}")
        return task

    @staticmethod
    def _check_revision(task: UnifiedTask, expected: int | None) -> None:
        if expected is not None and expected != task.revision:
            raise TaskManagementError(
                "TASK_STALE", f"task {task.id!r} revision {expected} is stale"
            )

    @staticmethod
    def _mutable(task: UnifiedTask) -> None:
        if task.status is UnifiedTaskStatus.ARCHIVED:
            raise TaskManagementError("TASK_ARCHIVED", f"task {task.id!r} is archived")
        if task.status is UnifiedTaskStatus.CANCELLED:
            raise TaskManagementError("TASK_CANCELLED", f"task {task.id!r} is cancelled")

    @staticmethod
    def _require_model_owner(
        task: UnifiedTask, *, actor: TaskActor, session_id: str | None
    ) -> None:
        """MODEL 只能操作主会话为自己的任务；无会话上下文的受信任宿主入口不受限。"""
        if actor is TaskActor.MODEL and session_id is not None:
            if task.links.primary_session_id != session_id:
                raise TaskManagementError(
                    "TASK_FORBIDDEN", f"task {task.id!r} belongs to another session"
                )

    # —— 读 ——

    def get(self, task_id: str) -> UnifiedTask | None:
        """按 ID 查任务：常驻表未命中时回查归档层（内存归档缓存 → 归档文件）。"""
        task = self._tasks.get(task_id)
        if task is not None:
            return task
        return self._archived_task(task_id)

    def list_tasks(
        self,
        *,
        status: UnifiedTaskStatus | None = None,
        category: TaskCategory | None = None,
        parent_id: str | None = None,
        workspace: str | None = None,
    ) -> list[UnifiedTask]:
        """列出任务：常驻表 + 最近归档（更老的归档按 ID 经 `get`/`history` 查询）。"""
        return [
            task
            for task in (*self._tasks.values(), *self._archived.values())
            if (status is None or task.status is status)
            and (category is None or task.category is category)
            and (parent_id is None or task.links.parent_id == parent_id)
            and (workspace is None or task.links.workspace == workspace)
        ]

    def history(self, task_id: str) -> tuple[TaskHistoryEntry, ...]:
        task = self.get(task_id)
        if task is None:
            raise TaskManagementError("TASK_NOT_FOUND", f"no task named {task_id!r}")
        return task.history

    def find_by_heartbeat(self, heartbeat_task_id: str) -> UnifiedTask | None:
        return next(
            (
                task
                for task in self._tasks.values()
                if task.links.heartbeat_task_id == heartbeat_task_id
            ),
            None,
        )

    # —— 真实执行控制与当前任务 ——

    def register_control(self, session_id: str, cancel: Callable[[str, str], None]) -> None:
        """注册宿主取消通道；由 bootstrap 注入，服务不 import 平台层。"""
        self._cancel_callbacks[session_id] = cancel

    def unregister_control(self, session_id: str) -> None:
        """按会话注销取消通道（无条件；归属明确的释放请用 `release_control`）。"""
        self._cancel_callbacks.pop(session_id, None)

    def release_control(self, session_id: str, cancel: Callable[[str, str], None]) -> bool:
        """仅当当前注册仍是 `cancel` 时才注销，返回是否移除。

        供 Agent 生命周期显式释放使用：旧 Agent 迟到的释放不能把同会话
        新 Agent 刚注册的有效取消通道一起删掉。
        """
        if self._cancel_callbacks.get(session_id) is not cancel:
            return False
        self._cancel_callbacks.pop(session_id, None)
        return True

    def clear_controls(self) -> None:
        """清空全部取消通道（Runtime 关闭时调用；逐条走 `unregister_control`）。"""
        for session_id in list(self._cancel_callbacks):
            self.unregister_control(session_id)

    def register_terminal_callback(self, callback: Callable[[str, str, str | None], None]) -> None:
        """登记任务终态回调（授权服务据此拒绝排队中的旧调用）。"""
        if callback not in self._terminal_callbacks:
            self._terminal_callbacks.append(callback)

    def _notify_terminal(self, task: UnifiedTask) -> None:
        session_id = task.links.primary_session_id
        for callback in tuple(self._terminal_callbacks):
            try:
                callback(task.id, str(task.status.value), session_id)
            except Exception:  # 审计旁路：终态登记失败不能回滚任务状态
                _LOGGER.exception("task terminal callback failed for %s", task.id)

    def revoke_authorization(self, authorization_ref: str) -> None:
        """撤权后所有引用该授权的未终态任务不得再进入执行。"""
        if authorization_ref:
            if not isinstance(authorization_ref, str):
                raise TaskManagementError("TASK_INVALID", "invalid task authorization ref")
            with self._budget_lock:
                self._revoked_refs.add(authorization_ref)
                # 保存失败仍在内存中拒绝执行并向调用方报错；重试同一引用也必须
                # 再保存，不能因已在内存集合内而把未落盘的撤权误报成功。
                self._save()

    def current_for_session(self, session_id: str) -> UnifiedTask | None:
        """同一时刻按主表登记先后裁决，不能比较不同任务各自的修订号。"""
        return self._latest_bound(session_id, active_only=True)

    def _latest_bound(self, session_id: str, *, active_only: bool) -> UnifiedTask | None:
        return max(
            (
                task
                for task in reversed(self._tasks.values())
                if task.links.primary_session_id == session_id
                and (not active_only or task.status not in TERMINAL)
            ),
            key=lambda task: task.updated_at,
            default=None,
        )

    def find_for_session(self, session_id: str) -> UnifiedTask | None:
        """会话绑定的任意任务（含已完成/终态），按更新时间裁决。

        `current_for_session` 只返回活动任务，任务转终态后通知状态就再也查不回来
        （R04 根因）。本方法不做状态过滤，专供通知回写/重启补偿按稳定 task_id 定位。
        """
        return self._latest_bound(session_id, active_only=False)

    def dispatch_for_session(self, session_id: str) -> UnifiedTask | None:
        """保留旧多任务的停止边界，不能因为新任务结束就自动重启更早的任务。"""
        for task in reversed(self._tasks.values()):
            if task.links.primary_session_id == session_id:
                # 最后登记项已结束就停；否则旧终态的迟到通知不能夺回执行权。
                return task if task.status in TERMINAL else self.current_for_session(session_id)
        archived_id = self._archived_bindings.get(session_id)
        if archived_id is None:
            return None
        archived = self._archived_task(archived_id)
        if (
            not archived
            or archived.status not in TERMINAL
            or archived.links.primary_session_id != session_id
        ):
            raise TaskManagementError(
                "TASK_STORE_CORRUPT", "cannot confirm archived session binding"
            )
        return archived

    def archive_blocks_dispatch(self, session_id: str) -> bool:
        """仅剩归档或无法排除归档绑定时，不回退旧 Goal；扫描不需逐会话回读冷任务。"""
        if self._archive_index_complete and session_id not in self._archived_bindings:
            return False
        return not any(task.links.primary_session_id == session_id for task in self._tasks.values())

    def workspace_change_blocked(self, session_id: str, target: str | None = None) -> bool:
        """空根的新候选不能遮住同会话其他非终态任务的执行目录。"""
        return any(
            task.links.primary_session_id == session_id
            and task.status not in TERMINAL
            and task.links.workspace
            and task.links.workspace != target
            for task in self._tasks.values()
        )

    def activate_for_session(self, task_id: str, session_id: str) -> UnifiedTask:
        """用户已启动的任务由程序激活并绑定主会话，模型无需重复管理调用。"""
        task = self._get(task_id)
        self._mutable(task)
        if task.links.authorization_ref in self._revoked_refs:
            raise TaskManagementError("TASK_FORBIDDEN", "authorization was revoked")
        if (
            task.source in (TaskSource.PROACTIVE, TaskSource.MODEL)
            and not task.links.authorization_ref
        ):
            raise TaskManagementError(
                "TASK_FORBIDDEN", "unauthorized proactive/model task cannot be activated"
            )
        self.bind_session(task_id, session_id)
        # 激活时补采（覆盖创建时尚未绑定工作区/旧 JSON 无基线的任务）；已有基线不重采。
        captured = self._capture_baseline(task)
        if task.status is UnifiedTaskStatus.PENDING:
            task.status = UnifiedTaskStatus.ACTIVE
            task.run_state = TaskRunState.IDLE.value
            self._touch(task, "activate", TaskActor.SYSTEM, detail=session_id)
            self._save()
        elif captured:
            self._save()
        return task

    def tool_execution_block_reason(self, session_id: str) -> str | None:
        """执行前最终校验：复用 TASK-06 守卫入口，统一任务状态也在此生效。"""
        task = self.current_for_session(session_id)
        if task is None:
            return None
        if task.links.authorization_ref in self._revoked_refs:
            return "unified task authorization was revoked"
        if task.status is UnifiedTaskStatus.PAUSED:
            return "unified task is paused"
        if task.status is UnifiedTaskStatus.CANCELLED:
            return "unified task is cancelled"
        if task.status is UnifiedTaskStatus.ARCHIVED:
            return "unified task is archived"
        return None

    def operation_scope(self, task_id: str) -> tuple[UnifiedTask, ...]:
        """只读解析持久父链；失权、失联或循环不产生可执行的 scope。"""
        tasks: list[UnifiedTask] = []
        seen: set[str] = set()
        current: str | None = task_id
        while current is not None:
            if current in seen:
                raise TaskManagementError("TASK_FORBIDDEN", "cyclic task operation scope")
            seen.add(current)
            task = self._get(current)
            if task.status not in (UnifiedTaskStatus.ACTIVE, UnifiedTaskStatus.BLOCKED):
                raise TaskManagementError("TASK_FORBIDDEN", "task operation scope is inactive")
            if task.links.authorization_ref in self._revoked_refs:
                raise TaskManagementError("TASK_FORBIDDEN", "task operation scope was revoked")
            TaskOperationMode(task.operation_mode)  # 内存投影也必须是已知档位。
            tasks.append(task)
            current = task.links.parent_id
        return tuple(tasks)

    def advance_from_evidence(
        self, task_id: str, *, workspace: Path | None
    ) -> tuple[UnifiedTask, list[str]]:
        """用实际工作区证据推进步骤：工具成功本身不构成完成证明。"""
        task = self._get(task_id)
        ready = {step.id for step in self.ready_steps(task_id)}
        advanced: list[str] = []
        steps = list(task.plan.steps)
        for index, step in enumerate(steps):
            if not step.evidence:
                continue
            if step.status not in (
                PlanStepStatus.RUNNING,
                PlanStepStatus.READY,
                PlanStepStatus.PENDING,
            ):
                continue
            if step.status is PlanStepStatus.PENDING and step.id not in ready:
                continue
            # 步骤证据可由模型经 task_plan_set 提议：禁止执行命令型验收条件
            # （fail-closed）；命令只能来自用户/可信入口设定的权威目标验收。
            outcome = evaluate_acceptance(
                GoalAcceptance(conditions=list(step.evidence)),
                workspace=workspace,
                allow_commands=False,
            )
            if not outcome.passed:
                continue
            steps[index] = step.model_copy(
                update={"status": PlanStepStatus.DONE, "result": "; ".join(outcome.evidence)}
            )
            advanced.append(step.id)
        if advanced:
            task.plan = task.plan.model_copy(update={"steps": tuple(steps)})
            task.stage_results = (
                *task.stage_results,
                *(f"evidence satisfied: {s}" for s in advanced),
            )[-200:]
            task.progress = self._progress(task)
            self._touch(task, "evidence_advance", TaskActor.SYSTEM, detail=",".join(advanced))
            self._save()
        return task, advanced

    def parallel_ready_steps(self, task_id: str) -> list[list[PlanStep]]:
        """返回可并行的批次；resource 相同的步骤被分到不同批次保守串行。"""
        batches: list[list[PlanStep]] = []
        used: list[set[str]] = []
        for step in self.ready_steps(task_id):
            if step.resource is None:
                if not batches:
                    batches.append([])
                    used.append(set())
                batches[0].append(step)
                continue
            index = next(
                (i for i, occupied in enumerate(used) if step.resource not in occupied), None
            )
            if index is None:
                batches.append([step])
                used.append({step.resource})
            else:
                batches[index].append(step)
                used[index].add(step.resource)
        return batches

    # —— 创建与任务书 ——

    def create(
        self,
        task_id: str,
        name: str,
        objective: str,
        *,
        description: str = "",
        category: TaskCategory = TaskCategory.IMMEDIATE,
        source: TaskSource = TaskSource.USER,
        actor: TaskActor = TaskActor.USER,
        priority: int = 50,
        requirements: Sequence[str] = (),
        constraints: Sequence[str] = (),
        deliverables: Sequence[str] = (),
        acceptance: Sequence[AcceptanceCondition] = (),
        workspace: str = "",
        parent_id: str | None = None,
        authorization_ref: str | None = None,
        trigger_key: str | None = None,
        proactive_claim_id: str | None = None,
        session_id: str | None = None,
        requirements_source_seq: int | None = None,
        round_limit: int = DEFAULT_TASK_ROUNDS,
        operation_mode: TaskOperationMode | str | None = None,
    ) -> UnifiedTask:
        """创建任务；非用户来源没有授权引用时停在 PENDING，不进入执行。

        `proactive_claim_id` 是主动认领归属（FINAL-01）：只由组合根的决策
        创建链（可信 SYSTEM 入口）传入并随任务持久化；心跳/用户入口不传。
        """
        existing = self._tasks.get(task_id)
        if existing is None:
            existing = self._archived_task(task_id, creating=True)
        if existing is not None:
            if trigger_key is not None and existing.links.trigger_key == trigger_key:
                return existing
            raise TaskManagementError("TASK_EXISTS", f"task {task_id!r} already exists")

        if type(round_limit) is not int or not 1 <= round_limit <= MAX_ROUND_INCREMENT:
            raise TaskManagementError("TASK_INVALID", "invalid round limit")
        try:
            requested_mode = (
                TaskOperationMode(operation_mode) if operation_mode is not None else None
            )
        except (TypeError, ValueError) as exc:
            raise TaskManagementError("TASK_INVALID", "invalid task operation mode") from exc
        effective_mode = requested_mode or TaskOperationMode.READ_ONLY
        inherited_ref = authorization_ref
        if parent_id is not None:
            parent = self._get(parent_id)
            self._mutable(parent)
            if parent.status in TERMINAL:
                raise TaskManagementError("TASK_CONFLICT", "terminal task cannot delegate")
            effective_mode = requested_mode or parent.operation_mode
            if narrow_task_operation(parent.operation_mode, effective_mode) != effective_mode:
                raise TaskManagementError(
                    "TASK_FORBIDDEN", "subtask cannot broaden parent operation mode"
                )
            if parent.links.workspace:
                if (
                    workspace
                    and Path(workspace).resolve() != Path(parent.links.workspace).resolve()
                ):
                    raise TaskManagementError(
                        "TASK_FORBIDDEN", "subtask cannot change parent workspace"
                    )
                workspace = parent.links.workspace
            if parent.links.authorization_ref is not None:
                if authorization_ref not in (None, parent.links.authorization_ref):
                    raise TaskManagementError(
                        "TASK_FORBIDDEN", "subtask cannot broaden parent authorization"
                    )
                inherited_ref = parent.links.authorization_ref

        if session_id and inherited_ref in self._revoked_refs:
            raise TaskManagementError("TASK_FORBIDDEN", "authorization was revoked")

        # SYSTEM 是装配层可信入口（driver / spawner），不是模型自我提权。
        authorized = actor in (TaskActor.USER, TaskActor.SYSTEM) or inherited_ref is not None
        status = (
            UnifiedTaskStatus.ACTIVE
            if authorized and source in (TaskSource.USER, TaskSource.SUBAGENT, TaskSource.SCHEDULE)
            else UnifiedTaskStatus.PENDING
        )
        now = self._now()
        brief = TaskBrief(
            objective=objective,
            requirements=list(requirements),
            constraints=list(constraints),
            deliverables=list(deliverables),
            acceptance=list(acceptance),
            source=source,
            updated_at=now,
        )
        normalized = _normalize_requirements(brief, version=1, source_seq=requirements_source_seq)
        task = UnifiedTask(
            id=task_id,
            name=name,
            description=description,
            category=category,
            source=source,
            status=status,
            priority=priority,
            brief=brief,
            operation_mode=effective_mode,
            round_budget=TaskRoundBudget(limit=round_limit, used=0),
            requirements_version=1,
            requirements_source_seq=requirements_source_seq,
            requirements_normalized=normalized,
            requirements_change_history=(
                RequirementsChangeEntry(
                    version=1,
                    source_seq=requirements_source_seq,
                    actor=actor,
                    normalized=normalized,
                    at=now,
                    reason="create",
                ),
            ),
            links=TaskLinks(
                workspace=workspace,
                primary_session_id=session_id,
                parent_id=parent_id,
                authorization_ref=inherited_ref,
                trigger_key=trigger_key,
                proactive_claim_id=proactive_claim_id,
            ),
            created_at=now,
            updated_at=now,
            history=(
                TaskHistoryEntry(action="create", actor=actor, reason="", at=now, detail=name),
            ),
        )
        # 创建即对声明的交付产物采基线（文件尚不存在记 None），后续不重复采集。
        self._capture_baseline(task)
        parent_task = self._get(parent_id) if parent_id is not None else None
        self._tasks[task_id] = task
        try:
            if parent_task is not None:
                before = (
                    parent_task.links.child_ids,
                    parent_task.history,
                    parent_task.revision,
                    parent_task.updated_at,
                )
                parent_task.links.child_ids = (*parent_task.links.child_ids, task_id)
                self._touch(parent_task, "delegate", actor, detail=task_id)
            self._save()
        except Exception:
            # 单实例同步写；写失败不能留下能被下一次 sweep 派发的幽灵任务。
            self._tasks.pop(task_id, None)
            if parent_task is not None:
                (
                    parent_task.links.child_ids,
                    parent_task.history,
                    parent_task.revision,
                    parent_task.updated_at,
                ) = before
            raise
        return task

    def ensure_triggered(
        self, task_id: str, source: TaskSource, external_ref: str, **kwargs: Any
    ) -> tuple[UnifiedTask, bool]:
        """调度/事件/心跳共用入口：同一 trigger_key 只创建一次，避免重复执行。"""
        trigger_key = f"{source.value}:{external_ref}"
        existing = next(
            (t for t in self._tasks.values() if t.links.trigger_key == trigger_key), None
        )
        if existing is not None:
            # 复用既有触发任务时补采一次基线（已有基线则不动）。
            if self._capture_baseline(existing):
                self._save()
            return existing, False
        created = self.create(
            task_id,
            kwargs.pop("name", task_id),
            kwargs.pop("objective", f"triggered by {trigger_key}"),
            source=source,
            trigger_key=trigger_key,
            **kwargs,
        )
        return created, True

    def propose_brief_change(
        self,
        task_id: str,
        patch: Mapping[str, Any],
        *,
        reason: str = "",
        source_event_seq: int,
        actor: TaskActor = TaskActor.MODEL,
        expected_revision: int | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """把自然语言变更请求登记为候选提案；只写提案，不改任务书、不提升版本。

        只能以 MODEL 身份调用，且 source_event_seq 必须指向真实用户消息；任何
        `amend_brief`（USER 路径）都不由本方法触发。
        """
        task = self._get(task_id)
        self._require_model_owner(task, actor=actor, session_id=session_id)
        self._check_revision(task, expected_revision)
        self._mutable(task)
        if actor is not TaskActor.MODEL:
            raise TaskManagementError(
                "TASK_FORBIDDEN", "brief change proposals can only be filed as MODEL"
            )
        if not self._has_real_user_event(task_id, source_event_seq):
            raise TaskManagementError(
                "TASK_SOURCE_EVENT_INVALID", "source_event_seq is not a real user message"
            )
        clean: dict[str, Any] = {}
        for key in _PROPOSAL_KEYS:
            if key not in patch or patch[key] is None:
                continue
            value = patch[key]
            if key == "acceptance":
                if not isinstance(value, (list, tuple)):
                    raise TaskManagementError("TASK_INVALID_PATCH", "acceptance must be a list")
                items: list[dict[str, Any]] = []
                for item in value:
                    if not isinstance(item, dict):
                        raise TaskManagementError(
                            "TASK_INVALID_PATCH", "acceptance items must be objects"
                        )
                    item_value = item.get("value")
                    kind_value = str(item.get("kind") or AcceptanceKind.FILE_EXISTS.value)
                    if kind_value == AcceptanceKind.COMMAND_EXIT_ZERO.value:
                        # 命令型验收只能由用户/可信入口直接设定权威目标验收；任务书提案
                        # 即使经用户确认也永不执行命令（核验入口 allow_commands=False），
                        # 写入只会得到永远无法核验的验收条件，直接在提案入口拒绝。
                        raise TaskManagementError(
                            "TASK_INVALID_PATCH",
                            "命令型验收条件不能写入任务书提案，只允许用户直接设定目标验收",
                        )
                    items.append(
                        {
                            "kind": kind_value,
                            "path": str(item.get("path") or ""),
                            "value": None if item_value is None else str(item_value),
                        }
                    )
                clean[key] = items
            elif key in ("requirements", "constraints", "deliverables"):
                if not isinstance(value, (list, tuple)):
                    raise TaskManagementError("TASK_INVALID_PATCH", f"{key} must be a list")
                clean[key] = [str(item) for item in value][:50]
            else:
                clean[key] = str(value)[:2_000]
        if not clean:
            raise TaskManagementError("TASK_INVALID_PATCH", "empty brief change proposal")
        base_version = task.requirements_version or 1
        needs_confirm = _brief_change_needs_confirm(task.brief, clean, reason)
        canonical = _proposal_canonical(
            task_id, base_version, source_event_seq, clean, reason, needs_confirm
        )
        digest = _proposal_digest(canonical)
        proposal: dict[str, Any] = {
            "task_id": task_id,
            "base_version": base_version,
            "patch": clean,
            "reason": reason[:200],
            "source_event_seq": source_event_seq,
            "source_event_verified": True,
            "actor": TaskActor.MODEL.value,
            "needs_confirm": needs_confirm,
            "confirm_token": digest[:16],
            "proposal_hash": digest,
            "at": self._now(),
        }
        task.brief_change_proposal = proposal
        self._touch(
            task, "propose_brief_change", TaskActor.MODEL, reason, detail=f"seq={source_event_seq}"
        )
        self._save()
        return dict(proposal)

    def amend_brief(
        self,
        task_id: str,
        *,
        objective: str | None = None,
        requirements: Sequence[str] | None = None,
        constraints: Sequence[str] | None = None,
        deliverables: Sequence[str] | None = None,
        acceptance: Sequence[AcceptanceCondition] | None = None,
        actor: TaskActor = TaskActor.USER,
        expected_revision: int | None = None,
        reason: str = "",
        source_seq: int | None = None,
        confirm_token: str | None = None,
        expected_proposal_hash: str | None = None,
    ) -> UnifiedTask:
        """用户修改任务书：验收条件版本提升、旧计划失效、旧核验结论作废。

        只有 USER 能进入本方法（含既有 PATCH API）；要求版本、来源 seq 与规范化摘要
        也只在这里写入，模型工具没有任何入口改写它们。若任务上挂着 MODEL 提案，
        本方法先做 hash/来源事件/显式确认校验，再只应用被确认的候选内容。

        CLOSE-03：`expected_proposal_hash` 是调用方（界面确认/拒绝）**看到提案时**
        记下的指纹——给出时要求当前提案仍在场且 hash 完全一致，否则拒绝（提案已被
        新提案替换或已被处理）。这封死两个时序漏洞：确认 A 实际生效 B；并发重复
        确认把同一提案应用两次、重复提升版本。直接 PATCH 入口不传该参数时仍受
        下面的 base_version 过期校验保护，不会误处理过期提案。
        """
        task = self._get(task_id)
        self._check_revision(task, expected_revision)
        self._mutable(task)
        if actor is not TaskActor.USER:
            raise TaskManagementError(
                "TASK_FORBIDDEN", "only the user can amend the task brief/acceptance"
            )
        # R08 确认链：有待确认提案时，先核验 hash 未被篡改、seq 指向真实用户事件、
        # 敏感修改带显式确认令牌；随后只应用提案里被用户确认过的候选内容。
        proposal = task.brief_change_proposal
        clear_proposal = False
        if expected_proposal_hash is not None:
            # CLOSE-03：绑定调用方看到的提案。提案已不在场（被处理/清空）或已被
            # 新提案替换 → 拒绝，让前端提示"提案已更新"并重新拉取最新内容。
            if not isinstance(proposal, dict) or not proposal:
                raise TaskManagementError(
                    "TASK_NO_PROPOSAL", "no pending brief change proposal for this task"
                )
            if str(proposal.get("proposal_hash") or "") != expected_proposal_hash:
                raise TaskManagementError(
                    "TASK_PROPOSAL_SUPERSEDED",
                    "brief change proposal changed; refresh and review the latest one",
                )
        if proposal is not None:
            try:
                pseq_raw = proposal.get("source_event_seq")
                pbase_raw = proposal.get("base_version", 0)
                if not isinstance(pseq_raw, (str, int, float)) or not isinstance(
                    pbase_raw, (str, int, float)
                ):
                    # int() 对非标量抛 TypeError → 与既有 TAMPERED 路径一致。
                    raise TypeError("proposal metadata must be scalar")
                pseq = int(pseq_raw)
                pbase = int(pbase_raw)
            except (TypeError, ValueError) as exc:
                raise TaskManagementError(
                    "TASK_PROPOSAL_TAMPERED", "brief change proposal metadata is invalid"
                ) from exc
            canonical = _proposal_canonical(
                task_id,
                pbase,
                pseq,
                dict(proposal.get("patch") or {}),
                str(proposal.get("reason", "")),
                bool(proposal.get("needs_confirm")),
            )
            if str(proposal.get("proposal_hash", "")) != _proposal_digest(canonical):
                raise TaskManagementError(
                    "TASK_PROPOSAL_TAMPERED", "brief change proposal hash mismatch"
                )
            if not self._has_real_user_event(task_id, pseq, proposal=proposal):
                raise TaskManagementError(
                    "TASK_SOURCE_EVENT_INVALID",
                    "proposal source_event_seq is not a real user message",
                )
            # CLOSE-03：提案必须基于当前要求版本。base_version 落后说明提案被后续
            # 直接修改（版本已提升）超越——过期提案不得再被确认生效。
            if pbase != (task.requirements_version or 1):
                raise TaskManagementError(
                    "TASK_PROPOSAL_SUPERSEDED",
                    "brief change proposal is based on an outdated requirements version",
                )
            token = confirm_token or _confirm_token_in(reason)
            if bool(proposal.get("needs_confirm")) and token != proposal.get("confirm_token"):
                raise TaskManagementError(
                    "TASK_CONFIRM_REQUIRED",
                    "ambiguous or weakening brief change needs an explicit confirm_token",
                )
            patch = dict(proposal.get("patch") or {})
            incoming = {
                "objective": objective,
                "requirements": None if requirements is None else [str(x) for x in requirements],
                "constraints": None if constraints is None else [str(x) for x in constraints],
                "deliverables": None if deliverables is None else [str(x) for x in deliverables],
                "acceptance": (
                    None
                    if acceptance is None
                    else [
                        {
                            "kind": c.kind.value,
                            "path": c.path,
                            "value": c.value,
                        }
                        for c in acceptance
                    ]
                ),
            }
            for key, offered in incoming.items():
                if offered is None or key not in patch:
                    continue
                if offered != patch[key]:
                    raise TaskManagementError(
                        "TASK_PROPOSAL_MISMATCH",
                        f"PATCH field {key!r} differs from the confirmed proposal",
                    )
            if "objective" in patch:
                objective = str(patch["objective"])
            if "requirements" in patch:
                requirements = [str(x) for x in patch["requirements"]]
            if "constraints" in patch:
                constraints = [str(x) for x in patch["constraints"]]
            if "deliverables" in patch:
                deliverables = [str(x) for x in patch["deliverables"]]
            if "acceptance" in patch:
                acceptance = tuple(
                    AcceptanceCondition.model_validate(item) for item in patch["acceptance"]
                )
            source_seq = pseq
            clear_proposal = True
        brief = task.brief
        # 变更前快照：交付产物或验收条件变化时才重采基线、作废旧核验。
        old_deliverables = tuple(brief.deliverables)
        old_acceptance = tuple((c.kind.value, c.path, c.value) for c in brief.acceptance)
        if objective is not None:
            brief.objective = objective
        if requirements is not None:
            brief.requirements = list(requirements)
        if constraints is not None:
            brief.constraints = list(constraints)
        if deliverables is not None:
            brief.deliverables = list(deliverables)
        if acceptance is not None:
            brief.acceptance = list(acceptance)
        brief_changed = any(
            value is not None
            for value in (objective, requirements, constraints, deliverables, acceptance)
        )
        baseline_reneeded = (
            tuple(brief.deliverables) != old_deliverables
            or tuple((c.kind.value, c.path, c.value) for c in brief.acceptance) != old_acceptance
        )
        if brief_changed:
            now = self._now()
            brief.revision += 1
            brief.updated_at = now
            version = (task.requirements_version or 1) + 1
            task.requirements_version = version
            if baseline_reneeded:
                # 交付产物/验收条件变了：重采基线并提升 baseline_version；旧核验作废。
                self._capture_baseline(task, force=True)
            if source_seq is not None:
                task.requirements_source_seq = source_seq
            normalized = _normalize_requirements(
                brief, version=version, source_seq=task.requirements_source_seq
            )
            task.requirements_normalized = normalized
            task.requirements_change_history = (
                *task.requirements_change_history,
                RequirementsChangeEntry(
                    version=version,
                    source_seq=task.requirements_source_seq,
                    actor=actor,
                    normalized=normalized,
                    at=now,
                    reason=reason,
                ),
            )[-200:]
            task.run_state = TaskRunState.IDLE.value
            task.plan = ExecutionPlan(
                mode=task.plan.mode,
                steps=tuple(
                    step.model_copy(
                        update={"status": PlanStepStatus.PENDING, "result": None, "failure": None}
                    )
                    if step.status is not PlanStepStatus.DONE
                    else step
                    for step in task.plan.steps
                ),
                revision=task.plan.revision + 1,
                invalidated=True,
                invalidated_reason=reason or "task brief changed",
            )
            task.verification = None
            task.progress = self._progress(task)
        if clear_proposal:
            # 提案已由可信用户确认并生效：清空候选，避免重复确认/二次应用。
            task.brief_change_proposal = None
        self._touch(task, "amend_brief", actor, reason)
        self._save()
        return task

    def reject_brief_change(
        self,
        task_id: str,
        *,
        actor: TaskActor = TaskActor.USER,
        reason: str = "",
        expected_proposal_hash: str | None = None,
    ) -> UnifiedTask:
        """FIX-05：用户拒绝变更提案——保留原任务要求，清空候选并留痕。

        只有 USER 能拒绝；没有待确认提案时报 TASK_NO_PROPOSAL。拒绝不影响
        requirements_version、基线与核验结论（原要求继续有效）。
        CLOSE-03：`expected_proposal_hash` 与确认遵循同一版本一致性规则——
        用户看到的提案与当前存储的不一致时拒绝，不误拒新提案。
        """
        task = self._get(task_id)
        self._mutable(task)
        if actor is not TaskActor.USER:
            raise TaskManagementError(
                "TASK_FORBIDDEN", "only the user can reject a brief change proposal"
            )
        proposal = task.brief_change_proposal
        if not isinstance(proposal, dict) or not proposal:
            raise TaskManagementError(
                "TASK_NO_PROPOSAL", f"task {task_id!r} has no pending brief change proposal"
            )
        if (
            expected_proposal_hash is not None
            and str(proposal.get("proposal_hash") or "") != expected_proposal_hash
        ):
            raise TaskManagementError(
                "TASK_PROPOSAL_SUPERSEDED",
                "brief change proposal changed; refresh and review the latest one",
            )
        task.brief_change_proposal = None
        self._touch(task, "reject_brief_change", actor, reason)
        self._save()
        return task

    # —— 执行计划 ——

    def set_plan(
        self,
        task_id: str,
        steps: Sequence[PlanStep],
        *,
        mode: PlanMode | None = None,
        actor: TaskActor = TaskActor.MODEL,
        expected_revision: int | None = None,
        reason: str = "",
    ) -> UnifiedTask:
        task = self._get(task_id)
        self._check_revision(task, expected_revision)
        self._mutable(task)
        chosen = mode or (PlanMode.DIRECT if len(steps) <= 1 else PlanMode.LIGHTWEIGHT)
        validated = _validate_plan_steps(steps, chosen)
        # 模型提交的计划必须是未执行状态：模型不能靠提交一个 DONE 步骤伪造进展。
        # evidence（验收条件）即使由模型提出，也只作为"待核验条件"保存——真正的
        # DONE 由 advance_from_evidence 读**实际工作区**裁决，模型无法自证。
        validated = tuple(
            step.model_copy(
                update={
                    "status": PlanStepStatus.PENDING,
                    "approval_id": None,
                    "result": None,
                    "failure": None,
                    "declared_result": None,
                }
            )
            for step in validated
        )
        task.plan = ExecutionPlan(
            mode=chosen,
            steps=validated,
            revision=task.plan.revision + 1,
            invalidated=False,
            invalidated_reason="",
        )
        task.progress = self._progress(task)
        self._touch(task, "set_plan", actor, reason)
        self._save()
        return task

    def ready_steps(self, task_id: str) -> list[PlanStep]:
        task = self._get(task_id)
        # BLOCKED 只表示"至少有一个步骤失败/等待核验"，不代表整个 DAG 都不可执行。
        # 失败节点的下游仍因依赖不满足而不 ready；与失败无关的独立节点继续可跑。
        if (
            task.status not in (UnifiedTaskStatus.ACTIVE, UnifiedTaskStatus.BLOCKED)
            or task.plan.invalidated
        ):
            return []
        done = {s.id for s in task.plan.steps if s.status is PlanStepStatus.DONE}
        return [
            step
            for step in task.plan.steps
            if step.status is PlanStepStatus.PENDING and all(dep in done for dep in step.depends_on)
        ]

    @staticmethod
    def _progress(task: UnifiedTask) -> float:
        if not task.plan.steps:
            return 0.0
        done = sum(1 for step in task.plan.steps if step.status is PlanStepStatus.DONE)
        return round(done / len(task.plan.steps), 4)

    def start_step(
        self, task_id: str, step_id: str, *, session_id: str | None = None
    ) -> UnifiedTask:
        task = self._get(task_id)
        self._mutable(task)
        if task.status not in (UnifiedTaskStatus.ACTIVE, UnifiedTaskStatus.BLOCKED):
            raise TaskManagementError("TASK_CONFLICT", "task is not active or blocked")
        ready = {step.id for step in self.ready_steps(task_id)}
        steps = list(task.plan.steps)
        index = next((i for i, s in enumerate(steps) if s.id == step_id), None)
        if index is None:
            raise TaskManagementError("TASK_NOT_FOUND", f"no plan step {step_id!r}")
        if steps[index].status is not PlanStepStatus.PENDING or step_id not in ready:
            raise TaskManagementError("TASK_CONFLICT", f"step {step_id!r} is not ready")
        steps[index] = steps[index].model_copy(
            update={"status": PlanStepStatus.RUNNING, "session_id": session_id}
        )
        task.plan = task.plan.model_copy(update={"steps": tuple(steps)})
        self._touch(task, "start_step", TaskActor.MODEL, detail=step_id)
        self._save()
        return task

    def advance_step(
        self, task_id: str, step_id: str, result: str, *, actor: TaskActor = TaskActor.SYSTEM
    ) -> UnifiedTask:
        task = self._get(task_id)
        steps = list(task.plan.steps)
        index = next((i for i, s in enumerate(steps) if s.id == step_id), None)
        if index is None:
            raise TaskManagementError("TASK_NOT_FOUND", f"no plan step {step_id!r}")
        if steps[index].status not in (PlanStepStatus.RUNNING, PlanStepStatus.READY):
            raise TaskManagementError("TASK_CONFLICT", f"step {step_id!r} is not running")
        if actor is TaskActor.MODEL:
            # 模型只能"声明"完成，不能自证完成：记录声明与阶段结果，但步骤保持
            # RUNNING、progress 不推进。真正的 DONE 由 advance_from_evidence
            # 读取工作区权威证据后裁决（见 driver 的 execute_unified_task_round）。
            steps[index] = steps[index].model_copy(
                update={"declared_result": result, "result": None}
            )
            task.plan = task.plan.model_copy(update={"steps": tuple(steps)})
            task.stage_results = (*task.stage_results, f"declared by model: {result}")[-200:]
            self._touch(task, "advance_step_declared", actor, detail=step_id)
            self._save()
            return task
        # SYSTEM/USER 的显式推进视为权威：置 DONE 并推进进度。
        steps[index] = steps[index].model_copy(
            update={"status": PlanStepStatus.DONE, "result": result, "failure": None}
        )
        task.plan = task.plan.model_copy(update={"steps": tuple(steps)})
        task.stage_results = (*task.stage_results, result)[-200:]
        task.progress = self._progress(task)
        self._touch(task, "advance_step", actor, detail=step_id)
        self._save()
        return task

    def fail_step(self, task_id: str, step_id: str, reason: str) -> UnifiedTask:
        task = self._get(task_id)
        steps = list(task.plan.steps)
        index = next((i for i, s in enumerate(steps) if s.id == step_id), None)
        if index is None:
            raise TaskManagementError("TASK_NOT_FOUND", f"no plan step {step_id!r}")
        steps[index] = steps[index].model_copy(
            update={"status": PlanStepStatus.FAILED, "failure": reason}
        )
        task.plan = task.plan.model_copy(update={"steps": tuple(steps)})
        task.failures = (*task.failures, reason)[-200:]
        if can_pause_task(task):
            task.status = UnifiedTaskStatus.BLOCKED
        self._touch(task, "fail_step", TaskActor.MODEL, reason, step_id)
        self._save()
        return task

    def _commit_approval_steps(
        self, task: UnifiedTask, steps: list[PlanStep], *, action: str, detail: str
    ) -> None:
        # 保留原对象引用。主表写失败时不能让运行中任务或下一次无关保存看见未确认的步骤。
        before = (task.plan, task.run_state, task.history, task.revision, task.updated_at)
        try:
            task.plan = task.plan.model_copy(update={"steps": tuple(steps)})
            if task.run_state == TaskRunState.WAIT_APPROVAL.value and not any(
                s.status is PlanStepStatus.AWAITING_APPROVAL for s in steps
            ):
                task.run_state = TaskRunState.IDLE.value
            self._touch(task, action, TaskActor.SYSTEM, detail=detail)
            self._save()
        except Exception:
            task.plan, task.run_state, task.history, task.revision, task.updated_at = before
            raise

    def mark_step_awaiting_approval(
        self, task_id: str, approval_id: str, *, resource: str | None = None
    ) -> str | None:
        """把受影响步骤标为等待审批；其余步骤保持 READY 可继续执行。"""
        task = self._get(task_id)
        steps = list(task.plan.steps)
        bound = [step for step in steps if step.approval_id == approval_id]
        if bound:
            return (
                bound[0].id
                if len(bound) == 1 and bound[0].status is PlanStepStatus.AWAITING_APPROVAL
                else None
            )
        ready = {step.id for step in self.ready_steps(task_id)}
        index = next(
            (
                i
                for i, step in enumerate(steps)
                if step.status is PlanStepStatus.RUNNING
                and (resource is None or step.resource == resource)
            ),
            None,
        )
        if index is None:
            index = next(
                (
                    i
                    for i, step in enumerate(steps)
                    if step.status is PlanStepStatus.PENDING
                    and step.id in ready
                    and (resource is None or step.resource == resource)
                ),
                None,
            )
        if index is None:
            return None
        steps[index] = steps[index].model_copy(
            update={
                "status": PlanStepStatus.AWAITING_APPROVAL,
                "approval_id": approval_id,
            }
        )
        self._commit_approval_steps(task, steps, action="await_approval", detail=approval_id)
        return steps[index].id

    def release_step_approval(
        self, approval_id: str, *, approved: bool, reason: str = "", task_id: str | None = None
    ) -> tuple[str, str] | None:
        """只释放记录所属任务中唯一匹配的等待步骤。兼容老调用时也禁止取首项。"""
        matches = [
            (task, i)
            for task in self._tasks.values()
            if task_id is None or task.id == task_id
            for i, step in enumerate(task.plan.steps)
            if step.approval_id == approval_id and step.status is PlanStepStatus.AWAITING_APPROVAL
        ]
        if len(matches) != 1:
            return None
        task, index = matches[0]
        steps = list(task.plan.steps)
        step = steps[index]
        steps[index] = step.model_copy(
            update={
                "status": (PlanStepStatus.RUNNING if approved else PlanStepStatus.PENDING),
                "approval_id": None,
                "failure": None if approved else (reason or "approval rejected"),
            }
        )
        self._commit_approval_steps(
            task, steps, action="release_approval", detail=f"{approval_id}:{step.id}"
        )
        return task.id, step.id

    def replan(
        self, task_id: str, steps: Sequence[PlanStep], *, mode: PlanMode | None = None
    ) -> UnifiedTask:
        """局部重规划：保留已完成步骤及其结果，只替换未完成的剩余部分。"""
        task = self._get(task_id)
        self._mutable(task)
        done = [step for step in task.plan.steps if step.status is PlanStepStatus.DONE]
        replaced = [
            step.model_copy(update={"approval_id": None})
            for step in steps
            if step.status is PlanStepStatus.PENDING
        ]
        chosen = mode or (
            PlanMode.DIRECT if len(done) + len(replaced) <= 1 else PlanMode.LIGHTWEIGHT
        )
        combined = [*done, *replaced]
        validated = _validate_plan_steps(combined, chosen)
        task.plan = ExecutionPlan(mode=chosen, steps=validated, revision=task.plan.revision + 1)
        if task.status is not UnifiedTaskStatus.PAUSED:
            task.status = UnifiedTaskStatus.ACTIVE
            task.run_state = TaskRunState.IDLE.value
        task.progress = self._progress(task)
        self._touch(task, "replan", TaskActor.MODEL, "local recovery")
        self._save()
        return task

    # —— 会话与协作 ——

    def bind_session(self, task_id: str, session_id: str) -> UnifiedTask:
        """一任务一主会话：重复绑定不同会话必须拒绝，避免上下文串扰。"""
        task = self._get(task_id)
        self._mutable(task)
        current = task.links.primary_session_id
        if current is not None and current != session_id:
            raise TaskManagementError(
                "TASK_CONFLICT", f"task {task_id!r} already bound to another primary session"
            )
        if current == session_id:
            return task
        task.links.primary_session_id = session_id
        self._touch(task, "bind_session", TaskActor.SYSTEM, detail=session_id)
        self._save()
        return task

    def bind_task_workspace(self, task_id: str, workspace: Path | str | None) -> UnifiedTask:
        """把会话实际工作区绑定回任务（创建入口未带 workspace 时），并补采基线。

        只在任务尚无工作区时写入，幂等；不 touch revision，避免打断调用方 CAS。
        """
        task = self._get(task_id)
        raw = str(workspace) if workspace else ""
        if raw and not task.links.workspace:
            task.links.workspace = raw
            self._capture_baseline(task)
            self._save()
        return task

    def attach_proactive_claim(self, task_id: str, claim_id: str) -> UnifiedTask:
        """把主动认领归属写回任务（FINAL-01，仅组合根可信入口；幂等）。

        两个用途：决策创建链的主写入路径（`create` 参数）之外，为历史任务
        自愈——旧决策任务缺归属字段但认领记录按 task_id 仍命中时，恢复其
        归属；以及认领重建后的归属对齐。写通后随任务持久化，重启保持。
        本方法**不在** `UnifiedTaskService` Protocol 上：模型与普通工具不可达，
        外部事件 payload 无法经任何公开接口改写归属。
        """
        task = self._get(task_id)
        if task.links.proactive_claim_id == claim_id:
            return task
        if task.links.proactive_claim_id is not None:
            raise TaskManagementError(
                "TASK_CONFLICT",
                f"task {task_id!r} already holds proactive claim {task.links.proactive_claim_id!r}",
            )
        task.links.proactive_claim_id = claim_id
        self._touch(task, "attach_proactive_claim", TaskActor.SYSTEM, detail=claim_id)
        self._save()
        return task

    def ensure_heartbeat_link(self, task_id: str, heartbeat_task_id: str) -> UnifiedTask:
        task = self._get(task_id)
        current = task.links.heartbeat_task_id
        if current is not None and current != heartbeat_task_id:
            raise TaskManagementError(
                "TASK_CONFLICT", f"task {task_id!r} already linked to another heartbeat task"
            )
        task.links.heartbeat_task_id = heartbeat_task_id
        self._touch(task, "heartbeat_link", TaskActor.SYSTEM, detail=heartbeat_task_id)
        self._save()
        return task

    def report_child(self, task_id: str, child_id: str, result: str, *, ok: bool) -> UnifiedTask:
        """子任务结果回传主任务；不提升父任务权限，也不自动声明父任务完成。"""
        task = self._get(task_id)
        child = self._get(child_id)
        if child.links.parent_id != task_id:
            raise TaskManagementError("TASK_FORBIDDEN", "not a child of this task")
        task.stage_results = (*task.stage_results, f"{child_id}: {result}")[-200:]
        # 迟到的子任务失败不能把已取消/暂停/已完成的父任务复活为 BLOCKED。
        if not ok and task.status in (UnifiedTaskStatus.ACTIVE, UnifiedTaskStatus.BLOCKED):
            task.status = UnifiedTaskStatus.BLOCKED
            task.failures = (*task.failures, f"child {child_id} failed: {result}")[-200:]
        # 子任务有新结果：清掉等待态，让驱动重新分类（WAIT_CHILD 不再空转）。
        task.run_state = TaskRunState.IDLE.value
        self._touch(task, "child_result", TaskActor.SYSTEM, detail=child_id)
        self._save()
        return task

    # —— 生命周期 ——

    def pause(
        self,
        task_id: str,
        *,
        actor: TaskActor = TaskActor.USER,
        reason: str = "",
        session_id: str | None = None,
    ) -> UnifiedTask:
        task = self._get(task_id)
        self._require_model_owner(task, actor=actor, session_id=session_id)
        if not can_pause_task(task):
            raise TaskManagementError("TASK_CONFLICT", f"cannot pause {task.status.value} task")
        changed = [task.model_copy()]
        task.status = UnifiedTaskStatus.PAUSED
        if task.run_state == TaskRunState.RUNNING.value:
            task.run_state = TaskRunState.IDLE.value
        self._touch(task, "pause", actor, reason)
        # 与 cancel 对称：暂停父任务后，非终态子任务也不再被后台驱动（T-02）。
        # 已由用户单独暂停的子任务保留其暂停来源，父恢复时不得误放开。
        for child_id in task.links.child_ids:
            child = self._tasks.get(child_id)
            if child is None or child.status in TERMINAL:
                continue
            if child.status is UnifiedTaskStatus.PAUSED and not child.pause_from_parent:
                continue
            changed.append(child.model_copy())
            child.status = UnifiedTaskStatus.PAUSED
            child.pause_from_parent = True
            self._touch(child, "pause_propagated", actor, reason)
        self._save_pause_control(changed)
        return task

    def resume(
        self,
        task_id: str,
        *,
        actor: TaskActor = TaskActor.USER,
        session_id: str | None = None,
    ) -> UnifiedTask:
        task = self._get(task_id)
        self._require_model_owner(task, actor=actor, session_id=session_id)
        if task.status is not UnifiedTaskStatus.PAUSED:
            raise TaskManagementError("TASK_CONFLICT", "only paused tasks can resume")
        if task.round_budget.exhausted:
            raise TaskManagementError("TASK_CONFLICT", "任务轮数已用完，请先追加轮数。")
        if not can_resume_task(task):
            raise TaskManagementError(
                "TASK_FORBIDDEN", "unauthorized proactive/model task cannot resume"
            )
        # 显式恢复才是新派发选择，晚到通知和模型调用不能重排停止边界。
        previous = self._tasks.copy()
        changed = [task.model_copy()]
        if actor is TaskActor.USER and task.links.primary_session_id:
            self._tasks[task_id] = self._tasks.pop(task_id)
        task.status = UnifiedTaskStatus.ACTIVE
        task.run_state = TaskRunState.IDLE.value
        self._touch(task, "resume", actor)
        # 只恢复"因父暂停而连带暂停"的子任务；用户单独暂停的子任务保持原状。
        for child_id in task.links.child_ids:
            child = self._tasks.get(child_id)
            if (
                child is not None
                and child.status is UnifiedTaskStatus.PAUSED
                and child.pause_from_parent
                and not child.round_budget.exhausted
                and not child.dispatch_pending
            ):
                changed.append(child.model_copy())
                child.status = UnifiedTaskStatus.ACTIVE
                child.pause_from_parent = False
                self._touch(child, "resume_propagated", actor)
        self._save_pause_control(changed, previous)
        return task

    def _save_pause_control(
        self, changed: list[UnifiedTask], previous: dict[str, UnifiedTask] | None = None
    ) -> None:
        """落盘失败时原位恢复父子任务；显式恢复还要撤销派发顺序变更。"""
        try:
            self._save()
        except Exception:
            if previous is not None:
                self._tasks = previous
            for before in changed:
                original = self._tasks[before.id]
                original.status = before.status
                original.run_state = before.run_state
                original.pause_from_parent = before.pause_from_parent
                original.history = before.history
                original.revision = before.revision
                original.updated_at = before.updated_at
            raise

    def cancel(
        self,
        task_id: str,
        *,
        actor: TaskActor = TaskActor.USER,
        reason: str = "",
        session_id: str | None = None,
    ) -> UnifiedTask:
        task = self._get(task_id)
        self._require_model_owner(task, actor=actor, session_id=session_id)
        if task.status in TERMINAL:
            return task
        task.status = UnifiedTaskStatus.CANCELLED
        task.dispatch_pending = False
        task.autonomy.enabled = False
        steps = [
            step.model_copy(
                update={
                    "status": PlanStepStatus.FAILED,
                    "failure": "cancelled",
                }
            )
            if step.status in (PlanStepStatus.RUNNING, PlanStepStatus.PENDING, PlanStepStatus.READY)
            else step
            for step in task.plan.steps
        ]
        task.plan = task.plan.model_copy(update={"steps": tuple(steps)})
        self._touch(task, "cancel", actor, reason)
        self._notify_terminal(task)
        for child_id in task.links.child_ids:
            child = self._tasks.get(child_id)
            if child is not None and child.status not in TERMINAL:
                child.status = UnifiedTaskStatus.CANCELLED
                child.dispatch_pending = False
                child.autonomy.enabled = False
                self._touch(child, "cancel_propagated", actor, reason)
                self._notify_terminal(child)
        self._save()
        # 真实取消：通知宿主 CancelToken，排队中的工具由执行前守卫再次拒绝。
        for target in (task, *(self._tasks.get(cid) for cid in task.links.child_ids)):
            if target is None:
                continue
            session_id = target.links.primary_session_id
            if session_id is None:
                continue
            callback = self._cancel_callbacks.get(session_id)
            if callback is not None:
                callback(session_id, reason or "unified task cancelled")
        return task

    def archive(
        self,
        task_id: str,
        *,
        actor: TaskActor = TaskActor.USER,
        session_id: str | None = None,
    ) -> UnifiedTask:
        task, resident = self._locate(task_id)
        if task is None:
            raise TaskManagementError("TASK_NOT_FOUND", f"no task named {task_id!r}")
        self._require_model_owner(task, actor=actor, session_id=session_id)
        if task.status not in (
            UnifiedTaskStatus.COMPLETED,
            UnifiedTaskStatus.CANCELLED,
        ):
            raise TaskManagementError("TASK_CONFLICT", "only terminal tasks can be archived")
        task.status = UnifiedTaskStatus.ARCHIVED
        task.autonomy.enabled = False
        self._touch(task, "archive", actor)
        self._notify_terminal(task)
        if resident:
            self._save()
        else:
            self._persist_archived(task)
        return task

    def complete(
        self,
        task_id: str,
        verification: TaskVerification,
        *,
        actor: TaskActor = TaskActor.SYSTEM,
        session_id: str | None = None,
    ) -> UnifiedTask:
        """模型只能声明完成；VERIFIED 必须由系统核验器或用户给出。"""
        task = self._get(task_id)
        self._require_model_owner(task, actor=actor, session_id=session_id)
        self._mutable(task)
        before = task.model_copy(deep=True)
        try:
            if actor is TaskActor.MODEL or verification.source is TaskActor.MODEL:
                verification = verification.model_copy(update={"verified": False})
                # FIX-01：模型（重新）声明完成 → 清掉等待态，让驱动能再次进入核验，
                # 否则 WAIT_INPUT/WAIT_VERIFY 会把后续声明卡死在轮询门外。
                task.run_state = TaskRunState.IDLE.value
            if verification.verified:
                task.status = UnifiedTaskStatus.COMPLETED
                task.dispatch_pending = False
                task.run_state = TaskRunState.DONE.value
                # R01：终态落盘与"待通知"标记同一次保存，进程若在后续异步通知完成
                # 前中断，重启可按 pending 标记补齐（幂等）。
                if task.notify_state in (None, ""):
                    task.notify_state = TaskNotifyPhase.PENDING.value
                # FIX-01：待结算标记与通知相位解耦。无论 notify_state 已是 read /
                # delivered 还是空，verified 终态都要落盘登记待结算，重启补偿据此补齐。
                task.settlement_pending = True
            task.verification = verification
            self._touch(
                task,
                "complete",
                actor,
                verification.reason,
                f"verified={verification.verified}",
            )
            self._save()
        except Exception:
            # 原位恢复：持有该对象的派发 finally 与无关保存不得看到虚假的终态。
            for name in type(task).model_fields:
                setattr(task, name, getattr(before, name))
            raise
        if verification.verified:
            # 外部终态登记必须晚于本任务的持久提交，失败交由既有补偿处理。
            self._notify_terminal(task)
        return task

    def evaluate_task_verification(
        self,
        task_id: str,
        *,
        workspace: Path | None,
        evidence: Sequence[str] = (),
        freshness: str | None = None,
        baseline_snapshot: Mapping[str, str | None] | None = None,
        require_fresh: bool | None = None,
        actor: TaskActor = TaskActor.SYSTEM,
    ) -> TaskVerification:
        """用统一任务任务书的权威验收条件裁决完成，与 Goal 走同一个 evaluator。

        不写任务状态、不持久化；调用方拿返回值决定是否 `complete`。模型 actor
        只能得到 `verified=False`。基线从任务对象读回（版本不符视为作废）；有有效
        基线（=明确声明了交付产物）时 freshness 才参与判定，证据来自会话工具事件，
        不由模型自报。无基线/旧任务保持历史行为：freshness 仍只是信息字段。
        """
        task = self._get(task_id)
        snapshot = (
            baseline_snapshot
            if baseline_snapshot is not None
            else self.baseline_snapshot_for(task_id)
        )
        need_fresh = snapshot is not None if require_fresh is None else require_fresh
        execution: dict[str, str] = {
            self._baseline_key(path): self.execution_evidence_for(task_id, path).value
            for path in (snapshot or {})
        }
        # task.brief.acceptance 可由模型提案（经用户确认）或步骤证据影响：
        # 不放行命令型验收条件（fail-closed），避免模型侧注入可执行命令。
        outcome = evaluate_acceptance(
            GoalAcceptance(
                conditions=list(task.brief.acceptance),
                version=task.requirements_version or 1,
            ),
            workspace=workspace,
            baseline_snapshot=snapshot,
            require_fresh=need_fresh,
            execution_evidence=execution,
            allow_commands=False,
        )
        declared_by_model = actor is TaskActor.MODEL
        reason = outcome.reason
        if declared_by_model:
            reason = f"{reason}；模型声明不作为核验结论"
        return TaskVerification(
            verified=outcome.passed and not declared_by_model,
            reason=reason,
            source=TaskActor.SYSTEM if declared_by_model else actor,
            evidence=(*outcome.evidence, *tuple(evidence)),
            freshness=freshness
            if freshness is not None
            else (outcome.freshness or FRESHNESS_UNKNOWN),
            require_fresh=need_fresh,
        )

    def set_run_state(self, task_id: str, state: str, *, reason: str = "") -> UnifiedTask:
        """只更新运行态，不改变业务 status / 核验 verification。"""
        task, resident = self._locate(task_id)
        if task is None:
            raise TaskManagementError("TASK_NOT_FOUND", f"no task named {task_id!r}")
        if task.run_state != state:
            task.run_state = state
            self._touch(task, "run_state", TaskActor.SYSTEM, reason, state)
            if resident:
                self._save()
            else:
                self._persist_archived(task)
        return task

    # —— FIX-01：无计划任务的首次执行 / 受控重规划派发 ——

    def _commit_budget(
        self, task: UnifiedTask, budget: TaskRoundBudget, action: str, actor: TaskActor, detail: str
    ) -> None:
        """同一次替换提交预算、水位与运行态。失败原位回滚，不能污染后续保存。"""
        previous = task.model_copy()
        try:
            task.round_budget = budget
            if actor is TaskActor.SYSTEM:
                task.run_state = TaskRunState.RUNNING.value
                task.dispatch_pending = True
            self._touch(task, action, actor, detail=detail)
            self._save()
        except Exception:
            task.round_budget = previous.round_budget
            task.dispatch_pending = previous.dispatch_pending
            task.run_state = previous.run_state
            task.history = previous.history
            task.updated_at = previous.updated_at
            task.revision = previous.revision
            raise

    def extend_round_budget(
        self, task_id: str, *, actor: TaskActor, additional: int, expected_revision: int
    ) -> UnifiedTask:
        """只允许所有者对已暂停的任务按展示的修订追加；追加不是恢复指令。"""
        with self._budget_lock:
            task = self._get(task_id)
            if actor is not TaskActor.USER:
                raise TaskManagementError("TASK_FORBIDDEN", "only the user can add rounds")
            if (
                type(expected_revision) is not int
                or type(additional) is not int
                or not (1 <= additional <= MAX_ROUND_INCREMENT)
            ):
                raise TaskManagementError("TASK_INVALID", "invalid revision or round increment")
            self._check_revision(task, expected_revision)
            if task.status is not UnifiedTaskStatus.PAUSED or task.dispatch_pending:
                raise TaskManagementError("TASK_CONFLICT", "请先暂停任务再追加轮数。")
            previous = task.round_budget
            if previous.limit + additional > 2**31 - 1:
                raise TaskManagementError("TASK_INVALID", "round limit too large")
            budget = TaskRoundBudget(limit=previous.limit + additional, used=previous.used)
            self._commit_budget(task, budget, "extend_rounds", actor, str(additional))
            return task

    def finish_dispatch(self, task: UnifiedTask, *, uncertain: bool) -> None:
        """结算预占标记；在成功的最后一次终验之后，才决定是否暂停。"""
        if not task.dispatch_pending or task.status in TERMINAL:
            return
        task.dispatch_pending = False
        try:
            if can_pause_task(task) and (uncertain or task.round_budget.exhausted):
                self.pause(
                    task.id,
                    actor=TaskActor.SYSTEM,
                    reason=(
                        "派发后结果未知，请先核对执行记录。"
                        if uncertain
                        else "任务总轮数已用完，请核对后追加。"
                    ),
                )
            else:
                self._save()
        except Exception:
            task.dispatch_pending = True
            raise

    def record_dispatch(
        self, task_id: str, action: str, *, session_id: str, expected_revision: int, event_seq: int
    ) -> bool:
        """在宿主会话锁内、入队前持久预占一轮。返回后无论送达与否均不退还。"""
        with self._budget_lock:
            task = self._get(task_id)
            self._check_revision(task, expected_revision)
            if (
                task.links.primary_session_id != session_id
                or self.dispatch_for_session(session_id) is not task
                or not can_pause_task(task)
                or task.dispatch_pending
                or task.links.authorization_ref in self._revoked_refs
            ):
                return False
            if task.round_budget.exhausted:
                self.pause(
                    task_id, actor=TaskActor.SYSTEM, reason="任务总轮数已用完，请核对后追加。"
                )
                return False
            current = task.round_budget
            budget = TaskRoundBudget(limit=current.limit, used=current.used + 1)
            self._commit_budget(task, budget, action, TaskActor.SYSTEM, str(event_seq))
            return True

    def dispatch_watermark(self, task_id: str, action_prefix: str) -> int | None:
        """最近一次（按 action 前缀）派发时的事件水位；从未派发返回 None。"""
        task = self._get(task_id)
        marks = [
            int(entry.detail)
            for entry in task.history
            if entry.action.startswith(action_prefix) and entry.detail.isdigit()
        ]
        return max(marks) if marks else None

    def has_any_dispatch(self, task_id: str) -> bool:
        task = self._get(task_id)
        return task.round_budget.used > 0 or any(
            entry.action.startswith("dispatch_") for entry in task.history
        )

    def first_execution_block_reason(self, task_id: str) -> str | None:
        """无计划新任务首次执行的前置门：返回拒绝原因，None 表示放行。

        只有"目标明确、授权有效、任务处于 ACTIVE"的未执行任务才能进入 Agent Loop；
        PENDING（未激活）、无目标、授权被撤销的任务一律不放行，不绕过权限。
        """
        task = self._get(task_id)
        if task.status is not UnifiedTaskStatus.ACTIVE:
            return f"task status is {task.status.value}"
        if not task.brief.objective.strip():
            return "task has no objective"
        if task.links.authorization_ref in self._revoked_refs:
            return "authorization was revoked"
        return None

    def set_notify_state(self, task_id: str, state: str, *, reason: str = "") -> UnifiedTask:
        """只更新通知态；通知失败绝不改变业务状态。终态归档任务也可回写。"""
        task, resident = self._locate(task_id)
        if task is None:
            raise TaskManagementError("TASK_NOT_FOUND", f"no task named {task_id!r}")
        if task.notify_state != state:
            task.notify_state = state
            self._touch(task, "notify_state", TaskActor.SYSTEM, reason, state)
            if resident:
                self._save()
            else:
                self._persist_archived(task)
        return task

    def set_settlement_pending(
        self, task_id: str, pending: bool, *, reason: str = ""
    ) -> UnifiedTask:
        """只更新终态待结算标记（FIX-01）；不改变业务/核验/通知任何状态。"""
        task, resident = self._locate(task_id)
        if task is None:
            raise TaskManagementError("TASK_NOT_FOUND", f"no task named {task_id!r}")
        if task.settlement_pending != pending:
            task.settlement_pending = pending
            self._touch(
                task,
                "settlement",
                TaskActor.SYSTEM,
                reason,
                "pending" if pending else "settled",
            )
            if resident:
                self._save()
            else:
                self._persist_archived(task)
        return task

    # —— 主动任务 ——

    def propose_autonomy(
        self,
        task_id: str,
        direction: str,
        *,
        actor: TaskActor = TaskActor.MODEL,
        session_id: str | None = None,
    ) -> UnifiedTask:
        """主动认知产生的候选意图只能登记方向，不能自行启用或执行。"""
        task = self._get(task_id)
        self._require_model_owner(task, actor=actor, session_id=session_id)
        self._mutable(task)
        task.autonomy = AutonomyConfig(
            enabled=False,
            direction=direction,
            max_rounds=task.autonomy.max_rounds,
            updated_by=actor,
            updated_at=self._now(),
        )
        self._touch(task, "propose_autonomy", actor, detail=direction)
        self._save()
        return task

    def set_autonomy(
        self,
        task_id: str,
        *,
        enabled: bool,
        direction: str | None = None,
        max_rounds: int | None = None,
        actor: TaskActor = TaskActor.USER,
    ) -> UnifiedTask:
        """用户可查询、修改、关闭自主任务配置；模型没有此权限。"""
        task = self._get(task_id)
        self._mutable(task)
        if actor is not TaskActor.USER:
            raise TaskManagementError("TASK_FORBIDDEN", "only the user can change autonomy")
        if enabled and task.source in (TaskSource.PROACTIVE, TaskSource.MODEL):
            if not task.links.authorization_ref:
                raise TaskManagementError(
                    "TASK_FORBIDDEN", "autonomy requires an explicit authorization reference"
                )
            if task.status is not UnifiedTaskStatus.PAUSED:
                task.status = UnifiedTaskStatus.ACTIVE
        task.autonomy = AutonomyConfig(
            enabled=enabled,
            direction=direction if direction is not None else task.autonomy.direction,
            max_rounds=max_rounds if max_rounds is not None else task.autonomy.max_rounds,
            updated_by=actor,
            updated_at=self._now(),
        )
        self._touch(task, "set_autonomy", actor, f"enabled={enabled}")
        self._save()
        return task

    # —— 恢复 ——

    def recover_interrupted(self) -> int:
        """重启后把 RUNNING 步骤判为结果未知，禁止盲目重试；返回恢复条数。"""
        recovered = 0
        for task in list(self._tasks.values()):
            if task.status in TERMINAL:
                continue
            steps = tuple(
                step.model_copy(
                    update={
                        "status": PlanStepStatus.FAILED,
                        "failure": _INTERRUPTED_STEP,
                    }
                )
                if step.status is PlanStepStatus.RUNNING
                else step
                for step in task.plan.steps
            )
            # 同一计划内位置稳定，64 个下标可完整写入一条历史；长步骤 ID 列表会被截断。
            positions = [
                str(i) for i, s in enumerate(task.plan.steps) if s.status is PlanStepStatus.RUNNING
            ]
            if positions:
                task.plan = task.plan.model_copy(update={"steps": steps})
                if task.status is not UnifiedTaskStatus.PAUSED:
                    task.status = UnifiedTaskStatus.BLOCKED
                task.failures = (*task.failures, "interrupted: result unknown")[-200:]
                self._touch(
                    task,
                    "recover",
                    TaskActor.SYSTEM,
                    "process restarted",
                    "steps:" + ",".join(positions),
                )
                recovered += 1
            if task.dispatch_pending:
                # 即使 DAG 尚无 RUNNING 步骤，也不能把已预占的轮次当作未派发。
                self._touch(task, "dispatch_interrupted", TaskActor.SYSTEM, "process restarted")
                self.finish_dispatch(task, uncertain=True)
                if not positions:
                    recovered += 1
            elif can_pause_task(task) and task.round_budget.exhausted:
                self.pause(
                    task.id, actor=TaskActor.SYSTEM, reason="任务总轮数已用完，请核对后追加。"
                )
        if recovered:
            self._save()
        return recovered
