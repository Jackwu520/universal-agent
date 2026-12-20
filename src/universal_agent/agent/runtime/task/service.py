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

import json
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from universal_agent.agent.kernel.types.clock import Clock, SystemClock
from universal_agent.agent.kernel.types.goal import AcceptanceCondition, GoalAcceptance
from universal_agent.agent.kernel.types.task import (
    AutonomyConfig,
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
    TaskNotifyState,
    TaskRunState,
    TaskSource,
    TaskVerification,
    UnifiedTask,
    UnifiedTaskStatus,
)
from universal_agent.agent.runtime.task.acceptance import (
    FRESHNESS_UNKNOWN,
    evaluate_acceptance,
)

_LOGGER = logging.getLogger(__name__)

TERMINAL = frozenset(
    {
        UnifiedTaskStatus.COMPLETED,
        UnifiedTaskStatus.CANCELLED,
        UnifiedTaskStatus.ARCHIVED,
    }
)


class TaskManagementError(ValueError):
    """统一任务的确定性错误；`code` 供 API/工具映射稳定错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _normalize_requirements(
    brief: TaskBrief, *, version: int, source_seq: int | None
) -> str:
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
        self._clock = clock or SystemClock()
        self._tasks: dict[str, UnifiedTask] = {}
        # 真实控制回调：由 bootstrap 注册，暂停/取消/撤权不只是改记录。
        self._cancel_callbacks: dict[str, Callable[[str, str], None]] = {}
        # 终态登记回调：由 bootstrap 接到授权服务，使排队中的旧调用在 handler 前被拒。
        # 回调签名 (task_id, status, session_id) -> None；异常不得影响任务状态落盘。
        self._terminal_callbacks: list[Callable[[str, str, str | None], None]] = []
        self._revoked_refs: set[str] = set()
        self._load()
        self.recover_interrupted()

    # —— 持久化 ——

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            entries: Sequence[Mapping[str, Any]] = raw.get("tasks", [])
            for entry in entries:
                task = UnifiedTask.model_validate(dict(entry))
                self._tasks[task.id] = task
        except (OSError, ValueError, TypeError) as exc:
            raise TaskManagementError(
                "TASK_STORE_CORRUPT", f"cannot load unified task store: {type(exc).__name__}"
            ) from exc

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "tasks": [t.model_dump(mode="json") for t in self._tasks.values()]}
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def _now(self) -> str:
        return self._clock.now().isoformat()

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

    # —— 读 ——

    def get(self, task_id: str) -> UnifiedTask | None:
        return self._tasks.get(task_id)

    def list_tasks(
        self,
        *,
        status: UnifiedTaskStatus | None = None,
        category: TaskCategory | None = None,
        parent_id: str | None = None,
        workspace: str | None = None,
    ) -> list[UnifiedTask]:
        return [
            task
            for task in self._tasks.values()
            if (status is None or task.status is status)
            and (category is None or task.category is category)
            and (parent_id is None or task.links.parent_id == parent_id)
            and (workspace is None or task.links.workspace == workspace)
        ]

    def history(self, task_id: str) -> tuple[TaskHistoryEntry, ...]:
        return self._get(task_id).history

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
        self._cancel_callbacks.pop(session_id, None)

    def register_terminal_callback(
        self, callback: Callable[[str, str, str | None], None]
    ) -> None:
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
            self._revoked_refs.add(authorization_ref)

    def current_for_session(self, session_id: str) -> UnifiedTask | None:
        """当前会话的活动任务：一个主会话最多一个，状态以最后更新时间裁决。"""
        candidates = [
            task
            for task in self._tasks.values()
            if task.links.primary_session_id == session_id
            and task.status
            in (
                UnifiedTaskStatus.PENDING,
                UnifiedTaskStatus.ACTIVE,
                UnifiedTaskStatus.PAUSED,
                UnifiedTaskStatus.BLOCKED,
            )
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda task: (task.updated_at, task.revision))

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
        if task.status is UnifiedTaskStatus.PENDING:
            task.status = UnifiedTaskStatus.ACTIVE
            task.run_state = TaskRunState.IDLE.value
            self._touch(task, "activate", TaskActor.SYSTEM, detail=session_id)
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
            outcome = evaluate_acceptance(
                GoalAcceptance(conditions=list(step.evidence)), workspace=workspace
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
        session_id: str | None = None,
        requirements_source_seq: int | None = None,
    ) -> UnifiedTask:
        """创建任务；非用户来源没有授权引用时停在 PENDING，不进入执行。"""
        if task_id in self._tasks:
            existing = self._tasks[task_id]
            if trigger_key is not None and existing.links.trigger_key == trigger_key:
                return existing
            raise TaskManagementError("TASK_EXISTS", f"task {task_id!r} already exists")

        inherited_ref = authorization_ref
        if parent_id is not None:
            parent = self._get(parent_id)
            self._mutable(parent)
            if parent.links.authorization_ref is not None:
                if authorization_ref not in (None, parent.links.authorization_ref):
                    raise TaskManagementError(
                        "TASK_FORBIDDEN", "subtask cannot broaden parent authorization"
                    )
                inherited_ref = parent.links.authorization_ref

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
        normalized = _normalize_requirements(
            brief, version=1, source_seq=requirements_source_seq
        )
        task = UnifiedTask(
            id=task_id,
            name=name,
            description=description,
            category=category,
            source=source,
            status=status,
            priority=priority,
            brief=brief,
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
            ),
            created_at=now,
            updated_at=now,
            history=(
                TaskHistoryEntry(action="create", actor=actor, reason="", at=now, detail=name),
            ),
        )
        self._tasks[task_id] = task
        if parent_id is not None:
            parent = self._get(parent_id)
            parent.links.child_ids = (*parent.links.child_ids, task_id)
            self._touch(parent, "delegate", actor, detail=task_id)
        self._save()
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
    ) -> UnifiedTask:
        """用户修改任务书：验收条件版本提升、旧计划失效、旧核验结论作废。

        只有 USER 能进入本方法；要求版本、来源 seq 与规范化摘要也只在这里写入，
        模型工具没有任何入口改写它们。
        """
        task = self._get(task_id)
        self._check_revision(task, expected_revision)
        self._mutable(task)
        if actor is not TaskActor.USER:
            raise TaskManagementError(
                "TASK_FORBIDDEN", "only the user can amend the task brief/acceptance"
            )
        brief = task.brief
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
        if brief_changed:
            now = self._now()
            brief.revision += 1
            brief.updated_at = now
            version = (task.requirements_version or 1) + 1
            task.requirements_version = version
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
        self._touch(task, "amend_brief", actor, reason)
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
        task.status = UnifiedTaskStatus.BLOCKED
        self._touch(task, "fail_step", TaskActor.MODEL, reason, step_id)
        self._save()
        return task

    def mark_step_awaiting_approval(
        self, task_id: str, approval_id: str, *, resource: str | None = None
    ) -> str | None:
        """把受影响步骤标为等待审批；其余步骤保持 READY 可继续执行。"""
        task = self._get(task_id)
        steps = list(task.plan.steps)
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
        task.plan = task.plan.model_copy(update={"steps": tuple(steps)})
        self._touch(task, "await_approval", TaskActor.SYSTEM, detail=approval_id)
        self._save()
        return steps[index].id

    def release_step_approval(
        self, approval_id: str, *, approved: bool, reason: str = ""
    ) -> tuple[str, str] | None:
        """审批结束后释放步骤：批准继续 RUNNING，拒绝回到 PENDING 供重规划。"""
        for task in self._tasks.values():
            steps = list(task.plan.steps)
            index = next(
                (i for i, step in enumerate(steps) if step.approval_id == approval_id), None
            )
            if index is None:
                continue
            step = steps[index]
            steps[index] = step.model_copy(
                update={
                    "status": (PlanStepStatus.RUNNING if approved else PlanStepStatus.PENDING),
                    "approval_id": None,
                    "failure": None if approved else (reason or "approval rejected"),
                }
            )
            task.plan = task.plan.model_copy(update={"steps": tuple(steps)})
            task.run_state = TaskRunState.IDLE.value
            self._touch(
                task,
                "release_approval",
                TaskActor.SYSTEM,
                detail=f"{approval_id}:{step.id}",
            )
            self._save()
            return task.id, step.id
        return None

    def replan(
        self, task_id: str, steps: Sequence[PlanStep], *, mode: PlanMode | None = None
    ) -> UnifiedTask:
        """局部重规划：保留已完成步骤及其结果，只替换未完成的剩余部分。"""
        task = self._get(task_id)
        self._mutable(task)
        done = [step for step in task.plan.steps if step.status is PlanStepStatus.DONE]
        replaced = [step for step in steps if step.status is PlanStepStatus.PENDING]
        chosen = mode or (
            PlanMode.DIRECT if len(done) + len(replaced) <= 1 else PlanMode.LIGHTWEIGHT
        )
        combined = [*done, *replaced]
        validated = _validate_plan_steps(combined, chosen)
        task.plan = ExecutionPlan(mode=chosen, steps=validated, revision=task.plan.revision + 1)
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
        task.links.primary_session_id = session_id
        self._touch(task, "bind_session", TaskActor.SYSTEM, detail=session_id)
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
        self, task_id: str, *, actor: TaskActor = TaskActor.USER, reason: str = ""
    ) -> UnifiedTask:
        task = self._get(task_id)
        if task.status not in (UnifiedTaskStatus.ACTIVE, UnifiedTaskStatus.BLOCKED):
            raise TaskManagementError("TASK_CONFLICT", f"cannot pause {task.status.value} task")
        task.status = UnifiedTaskStatus.PAUSED
        self._touch(task, "pause", actor, reason)
        # 与 cancel 对称：暂停父任务后，非终态子任务也不再被后台驱动（T-02）。
        # 已由用户单独暂停的子任务保留其暂停来源，父恢复时不得误放开。
        for child_id in task.links.child_ids:
            child = self._tasks.get(child_id)
            if child is None or child.status in TERMINAL:
                continue
            if child.status is UnifiedTaskStatus.PAUSED and not child.pause_from_parent:
                continue
            child.status = UnifiedTaskStatus.PAUSED
            child.pause_from_parent = True
            self._touch(child, "pause_propagated", actor, reason)
        self._save()
        return task

    def resume(self, task_id: str, *, actor: TaskActor = TaskActor.USER) -> UnifiedTask:
        task = self._get(task_id)
        if task.status is not UnifiedTaskStatus.PAUSED:
            raise TaskManagementError("TASK_CONFLICT", "only paused tasks can resume")
        if (
            task.source in (TaskSource.PROACTIVE, TaskSource.MODEL)
            and not task.links.authorization_ref
        ):
            raise TaskManagementError(
                "TASK_FORBIDDEN", "unauthorized proactive/model task cannot resume"
            )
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
            ):
                child.status = UnifiedTaskStatus.ACTIVE
                child.pause_from_parent = False
                self._touch(child, "resume_propagated", actor)
        self._save()
        return task

    def cancel(
        self, task_id: str, *, actor: TaskActor = TaskActor.USER, reason: str = ""
    ) -> UnifiedTask:
        task = self._get(task_id)
        if task.status in TERMINAL:
            return task
        task.status = UnifiedTaskStatus.CANCELLED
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

    def archive(self, task_id: str, *, actor: TaskActor = TaskActor.USER) -> UnifiedTask:
        task = self._get(task_id)
        if task.status not in (
            UnifiedTaskStatus.COMPLETED,
            UnifiedTaskStatus.CANCELLED,
        ):
            raise TaskManagementError("TASK_CONFLICT", "only terminal tasks can be archived")
        task.status = UnifiedTaskStatus.ARCHIVED
        task.autonomy.enabled = False
        self._touch(task, "archive", actor)
        self._notify_terminal(task)
        self._save()
        return task

    def complete(
        self,
        task_id: str,
        verification: TaskVerification,
        *,
        actor: TaskActor = TaskActor.SYSTEM,
    ) -> UnifiedTask:
        """模型只能声明完成；VERIFIED 必须由系统核验器或用户给出。"""
        task = self._get(task_id)
        self._mutable(task)
        if actor is TaskActor.MODEL or verification.source is TaskActor.MODEL:
            verification = verification.model_copy(update={"verified": False})
        if verification.verified:
            task.status = UnifiedTaskStatus.COMPLETED
            task.run_state = TaskRunState.DONE.value
            self._notify_terminal(task)
        task.verification = verification
        self._touch(
            task,
            "complete",
            actor,
            verification.reason,
            f"verified={verification.verified}",
        )
        self._save()
        return task

    def evaluate_task_verification(
        self,
        task_id: str,
        *,
        workspace: Path | None,
        evidence: Sequence[str] = (),
        freshness: str | None = None,
        baseline_snapshot: Mapping[str, str | None] | None = None,
        actor: TaskActor = TaskActor.SYSTEM,
    ) -> TaskVerification:
        """用统一任务任务书的权威验收条件裁决完成，与 Goal 走同一个 evaluator。

        不写任务状态、不持久化；调用方拿返回值决定是否 `complete`。模型 actor
        只能得到 `verified=False`。`baseline_snapshot` 只影响证据新旧程度。
        """
        task = self._get(task_id)
        outcome = evaluate_acceptance(
            GoalAcceptance(
                conditions=list(task.brief.acceptance),
                version=task.requirements_version or 1,
            ),
            workspace=workspace,
            baseline_snapshot=baseline_snapshot,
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
            freshness=freshness if freshness is not None else (outcome.freshness or FRESHNESS_UNKNOWN),
        )

    def set_run_state(self, task_id: str, state: str, *, reason: str = "") -> UnifiedTask:
        """只更新运行态，不改变业务 status / 核验 verification。"""
        task = self._get(task_id)
        if task.run_state != state:
            task.run_state = state
            self._touch(task, "run_state", TaskActor.SYSTEM, reason, state)
            self._save()
        return task

    def set_notify_state(self, task_id: str, state: str, *, reason: str = "") -> UnifiedTask:
        """只更新通知态；通知失败绝不改变业务状态。"""
        task = self._get(task_id)
        if task.notify_state != state:
            task.notify_state = state
            self._touch(task, "notify_state", TaskActor.SYSTEM, reason, state)
            self._save()
        return task

    # —— 主动任务 ——

    def propose_autonomy(
        self, task_id: str, direction: str, *, actor: TaskActor = TaskActor.MODEL
    ) -> UnifiedTask:
        """主动认知产生的候选意图只能登记方向，不能自行启用或执行。"""
        task = self._get(task_id)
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
        for task in self._tasks.values():
            if task.status in TERMINAL:
                continue
            steps = tuple(
                step.model_copy(
                    update={
                        "status": PlanStepStatus.FAILED,
                        "failure": "interrupted: result unknown, no blind retry",
                    }
                )
                if step.status is PlanStepStatus.RUNNING
                else step
                for step in task.plan.steps
            )
            if any(step.status is PlanStepStatus.FAILED for step in steps) and any(
                step.status is PlanStepStatus.RUNNING for step in task.plan.steps
            ):
                task.plan = task.plan.model_copy(update={"steps": steps})
                task.status = UnifiedTaskStatus.BLOCKED
                task.failures = (*task.failures, "interrupted: result unknown")[-200:]
                self._touch(task, "recover", TaskActor.SYSTEM, "process restarted")
                recovered += 1
        if recovered:
            self._save()
        return recovered
