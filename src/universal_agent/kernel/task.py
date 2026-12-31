"""统一任务的数据契约：任务书、执行计划、依赖图与生命周期。

这个文件只放**形状与不变量**，不放执行逻辑。它和 Goal / Todo / TaskMemory 的分工：

- `Goal` 回答"这件事怎样算做完、现在还算不算在做"，验收条件只有用户入口能改；
- `TodoItem` 回答一个 turn 内的短清单；
- `TaskMemory` 是会话事件折叠出的任务工作记忆；
- 本文件的 `UnifiedTask` 是跨会话的**管理投影**：把用户任务书、模型执行计划、
  一任务一主会话、父子任务、后台触发引用与恢复审计收在一个实体里。

模型可以改自己的执行计划，不能改用户任务书里的原文与权威验收条件；模型声明完成
不能写入 `verified=True`。这些边界在契约里可见，在服务层强制执行。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field, model_validator

from universal_agent.kernel.goal import AcceptanceCondition

_TASK_ID_MAX = 64
_TEXT_MAX = 2_000
_SHORT_MAX = 240
_MAX_STEPS = 64
_MAX_HISTORY = 200
_ACCEPTANCE_MAX = 20
DEFAULT_TASK_ROUNDS = 20
MAX_ROUND_INCREMENT = 10_000


class UnifiedTaskStatus(StrEnum):
    """统一任务状态。相位与调度分离：状态只描述"现在算什么"。"""

    PENDING = "pending"
    ACTIVE = "active"
    PAUSED = "paused"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    ARCHIVED = "archived"


class TaskOperationMode(StrEnum):
    """持久的任务操作上限；不是系统授权，任何档位都不能跳过审批。"""

    READ_ONLY = "read_only"
    LIMITED_EDIT = "limited_edit"
    CONTROLLED_EXECUTION = "controlled_execution"


def narrow_task_operation(
    base: TaskOperationMode, requested: TaskOperationMode
) -> TaskOperationMode:
    """父子任务只取更窄的上限；非法值不得静默回落到宽权限。"""
    order = tuple(TaskOperationMode)
    return order[min(order.index(base), order.index(requested))]


class TaskCategory(StrEnum):
    """任务类别，决定默认规划粒度，不决定执行权限。"""

    IMMEDIATE = "immediate"
    MULTI_STEP = "multi_step"
    CONTINUOUS = "continuous"
    PERIODIC = "periodic"
    EXPLORATION = "exploration"
    COLLABORATION = "collaboration"


class TaskSource(StrEnum):
    """来源同时是权限标签：PROACTIVE/MODEL 不能自己获得外部执行授权。"""

    USER = "user"
    MODEL = "model"
    PROACTIVE = "proactive"
    SCHEDULE = "schedule"
    SUBAGENT = "subagent"


class TaskActor(StrEnum):
    """操作者身份。默认值一律取最小权限的 MODEL。"""

    USER = "user"
    MODEL = "model"
    SYSTEM = "system"


class PlanMode(StrEnum):
    """渐进式规划：简单任务不强制生成 DAG。"""

    DIRECT = "direct"
    LIGHTWEIGHT = "lightweight"
    DAG = "dag"


class PlanStepStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class TaskRunState(StrEnum):
    """运行态：与业务 status、核验 verification 分开，通知失败不得改写它。"""

    IDLE = "idle"
    RUNNING = "running"
    WAIT_CHILD = "wait_child"
    WAIT_APPROVAL = "wait_approval"
    WAIT_VERIFY = "wait_verify"
    # FIX-01：无计划任务已派发过首次执行（或重规划），模型既未产出计划也未声明完成，
    # 且没有新的用户输入。驱动停止轮询防空转；用户回复（新 USER_MESSAGE）后恢复驱动。
    WAIT_INPUT = "wait_input"
    BLOCKED = "blocked"
    DONE = "done"


class RequirementsChangeEntry(BaseModel):
    """一次用户要求变更的规范化摘要；只有 USER 入口可以追加。"""

    version: int = Field(ge=1)
    source_seq: int | None = None
    actor: TaskActor = TaskActor.USER
    normalized: str = Field(default="", max_length=_TEXT_MAX)
    at: str = ""
    reason: str = Field(default="", max_length=_SHORT_MAX)


class TaskBrief(BaseModel):
    """任务书：用户希望完成什么。模型工具不能改写 `objective/acceptance`。"""

    objective: str = Field(min_length=1, max_length=_TEXT_MAX)
    requirements: list[str] = Field(default_factory=list, max_length=50)
    constraints: list[str] = Field(default_factory=list, max_length=50)
    deliverables: list[str] = Field(default_factory=list, max_length=50)
    acceptance: list[AcceptanceCondition] = Field(default_factory=list, max_length=_ACCEPTANCE_MAX)
    source: TaskSource = TaskSource.USER
    revision: int = Field(default=1, ge=1)
    updated_at: str = ""


class PlanStep(BaseModel):
    """执行计划中的一个节点。`depends_on` 只引用同一计划内的步骤 ID。

    `evidence` 是程序判定这一步是否真正完成的**可靠证据**（现有 AcceptanceCondition
    契约，读实际工作区），不是模型自述；`resource` 是冲突键，键相同的步骤不得并行。
    """

    id: str = Field(min_length=1, max_length=_SHORT_MAX)
    title: str = Field(min_length=1, max_length=_TEXT_MAX)
    depends_on: tuple[str, ...] = ()
    status: PlanStepStatus = PlanStepStatus.PENDING
    result: str | None = Field(default=None, max_length=_TEXT_MAX)
    failure: str | None = Field(default=None, max_length=_TEXT_MAX)
    # 模型声明的完成结果——**不等于已完成**。只有 SYSTEM/USER 的权威核验
    # （advance_from_evidence）才能把 status 置 DONE；MODEL 的 advance 只写这里。
    declared_result: str | None = Field(default=None, max_length=_TEXT_MAX)
    session_id: str | None = None
    evidence: tuple[AcceptanceCondition, ...] = ()
    resource: str | None = Field(default=None, max_length=_SHORT_MAX)
    approval_id: str | None = Field(default=None, max_length=_SHORT_MAX)


class ExecutionPlan(BaseModel):
    """执行计划：由模型自主创建、调整、合并；用户任务书不随计划变化。"""

    mode: PlanMode = PlanMode.DIRECT
    steps: tuple[PlanStep, ...] = Field(default_factory=tuple, max_length=_MAX_STEPS)
    revision: int = Field(default=1, ge=1)
    invalidated: bool = False
    invalidated_reason: str = ""

    @property
    def is_dag(self) -> bool:
        """正式 DAG 计划判定：上下文归一时据此避免 Todo 重复呈现同一份计划。"""
        return self.mode is PlanMode.DAG and bool(self.steps)

    @model_validator(mode="after")
    def _check_steps(self) -> ExecutionPlan:
        ids = [step.id for step in self.steps]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate plan step id")
        known = set(ids)
        for step in self.steps:
            if any(dep not in known for dep in step.depends_on):
                raise ValueError(f"unknown dependency in plan step {step.id!r}")
        return self


class TaskLinks(BaseModel):
    """与既有子系统的引用关系；不复制它们的状态。"""

    workspace: str = ""
    primary_session_id: str | None = None
    parent_id: str | None = None
    child_ids: tuple[str, ...] = ()
    schedule_id: str | None = None
    heartbeat_task_id: str | None = None
    authorization_ref: str | None = None
    trigger_key: str | None = None
    event_refs: tuple[str, ...] = ()
    # FINAL-01：主动认领归属。由组合根在主动决策创建任务时**程序写入**
    # （bootstrap/application `_claim_and_ensure` → UnifiedTaskService.create /
    # attach_proactive_claim），随任务持久化、重启后保持；模型、普通工具与
    # 外部事件 payload 没有写入口（`ensure_triggered` 的调用点只有组合根决策
    # 链与心跳 API，心跳 API 不传该字段；本字段也不在工具可见的 Protocol 上）。
    # None = 非主动决策任务（旧 JSON 缺键取默认值，行为与引入前一致）。
    # 认领门（bootstrap/persistent `_proactive_claim_gate`）以本字段为主判定
    # 依据，不再依赖 ProactiveStore 记录的存在性——记录被淘汰/丢失只影响
    # "当前证明"（缺证明 → 以明确原因保守拒绝），不改变任务性质。
    proactive_claim_id: str | None = None


class TaskRoundBudget(BaseModel, frozen=True, extra="forbid"):
    """正式任务的持久派发额度，不是会话轮号、自主配置或单轮工具步数。"""

    limit: int = Field(strict=True, ge=1, le=2**31 - 1)
    used: int = Field(strict=True, ge=0)

    @model_validator(mode="after")
    def _check_usage(self) -> TaskRoundBudget:
        if self.used > self.limit:
            raise ValueError("task round usage exceeds limit")
        return self

    @property
    def exhausted(self) -> bool:
        return self.used >= self.limit


class AutonomyConfig(BaseModel):
    """自主任务配置。默认关闭；候选意图不能自动获得执行权限。"""

    enabled: bool = False
    direction: str = Field(default="", max_length=_TEXT_MAX)
    max_rounds: int = Field(default=0, ge=0)
    updated_by: TaskActor = TaskActor.USER
    updated_at: str = ""


class ExecutionEvidence(StrEnum):
    """交付产物的本轮执行证据（由会话工具事件投影，不由模型自报）。"""

    CREATED = "created"  # 基线不存在 + 本轮成功写入
    UPDATED = "updated"  # 基线已存在 + 本轮成功写入
    EXECUTED = "executed"  # 本轮成功执行过引用该路径的 exec/destructive 工具；FIX-02 起不再证明文件生成/更新
    UNKNOWN = "unknown"  # 没有可核对的本轮执行证据


class TaskVerification(BaseModel):
    """完成核验结论。只有可信核验器/用户可以给出 `verified=True`。

    `freshness` 描述证据相对本轮的新旧程度，默认 `unknown`；不由模型声明填充，
    只能由核验器按调用方提供的基线推导或由调用方显式传入。
    `require_fresh` 是本轮交付语义的明确标记：为 True 时，内容未变化且无本轮
    执行证据的交付产物不得判为通过（见 acceptance.evaluate_acceptance）。
    """

    verified: bool = False
    reason: str = Field(default="", max_length=_TEXT_MAX)
    source: TaskActor = TaskActor.SYSTEM
    evidence: tuple[str, ...] = ()
    freshness: str = "unknown"
    require_fresh: bool = False


class TaskHistoryEntry(BaseModel):
    action: str
    actor: TaskActor
    reason: str = ""
    at: str = ""
    detail: str = ""


class UnifiedTask(BaseModel):
    """跨会话的统一任务投影。"""

    id: str = Field(min_length=1, max_length=_TASK_ID_MAX)
    name: str = Field(min_length=1, max_length=_SHORT_MAX)
    description: str = Field(default="", max_length=_TEXT_MAX)
    category: TaskCategory = TaskCategory.IMMEDIATE
    source: TaskSource = TaskSource.USER
    status: UnifiedTaskStatus = UnifiedTaskStatus.PENDING
    priority: int = Field(default=50, ge=0, le=100)
    # 仅创建时由可信入口设定；旧记录缺键按最小权限恢复，损坏值由模型校验拒绝。
    operation_mode: TaskOperationMode = TaskOperationMode.READ_ONLY
    brief: TaskBrief
    plan: ExecutionPlan = Field(default_factory=ExecutionPlan)
    links: TaskLinks = Field(default_factory=TaskLinks)
    autonomy: AutonomyConfig = Field(default_factory=AutonomyConfig)
    # 旧记录从启用预算起计量；缺整个对象才初始化，损坏的用量不能静默清零。
    round_budget: TaskRoundBudget = Field(
        default_factory=lambda: TaskRoundBudget(limit=DEFAULT_TASK_ROUNDS, used=0)
    )
    # run_state 可能被审批、子任务等中途修改，不能用作“预占后本轮已结算”的证明。
    dispatch_pending: bool = Field(default=False, strict=True)
    progress: float = Field(default=0.0, ge=0.0, le=1.0)
    stage_results: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()
    verification: TaskVerification | None = None
    # 要求版本权威：旧 JSON 缺这些键时取默认值，不影响原有 status/verification 语义。
    requirements_version: int | None = None
    requirements_source_seq: int | None = None
    requirements_normalized: str | None = Field(default=None, max_length=_TEXT_MAX)
    requirements_change_history: tuple[RequirementsChangeEntry, ...] = Field(default_factory=tuple)
    # R08：模型提出的任务书变更候选提案（未生效）。actor 恒为 MODEL，确认只能通过 USER
    # 入口 amend_brief；旧 JSON 缺此键时取 None，不影响原有版本/基线语义。
    brief_change_proposal: dict[str, Any] | None = None
    # 交付产物基线：只覆盖 brief.deliverables 明确声明的路径（不是全工作区扫描）。
    # 值为创建/激活（或 amend 重采）时该路径的 sha256；None 表示当时不存在/不可读。
    # baseline_requirements_version 把基线与要求版本绑定，防止跨版本/跨任务复用；
    # 三者均为 None 时是旧 JSON，行为与引入基线之前完全一致。
    task_baseline: dict[str, str | None] | None = None
    baseline_version: int | None = None
    baseline_requirements_version: int | None = None
    baseline_captured_at: str | None = None
    # 四态分离：status=业务、verification=核验、run_state=运行、notify_state=通知。
    run_state: str | None = None
    notify_state: str | None = None
    # 终态结算标记（FIX-01）：与通知相位 notify_state 解耦，旧 JSON 缺键取 False。
    # complete(verified=True) 落盘时置 True，权限/审批/子任务结算成功后才清 False；
    # 中断窗口由启动补偿 reconcile_terminal_settlements 按此标记幂等补齐。
    settlement_pending: bool = False
    # 子任务因父任务暂停而被连带暂停（resume 时只恢复这些，不误恢复用户单独暂停的）。
    pause_from_parent: bool = False
    created_at: str = ""
    updated_at: str = ""
    revision: int = Field(default=1, ge=1)
    history: tuple[TaskHistoryEntry, ...] = Field(default_factory=tuple, max_length=_MAX_HISTORY)

    @property
    def authoritative(self) -> bool:
        return self.source is TaskSource.USER and bool(self.brief.acceptance)


@runtime_checkable
class UnifiedTaskService(Protocol):
    """工具看到的统一任务服务形状。

    实现放在 `task/service.py`，由装配处塞进 `ToolContext.services`。
    工具层不能 import runtime，因此这里只声明签名；默认身份一律是最小权限的 MODEL。
    """

    def get(self, task_id: str) -> UnifiedTask | None: ...

    def current_for_session(self, session_id: str) -> UnifiedTask | None: ...

    def list_tasks(self, **filters: Any) -> list[UnifiedTask]: ...

    def bind_session(self, task_id: str, session_id: str) -> UnifiedTask: ...

    def bind_task_workspace(self, task_id: str, workspace: Path | str | None) -> UnifiedTask: ...

    def create(self, task_id: str, name: str, objective: str, **kwargs: Any) -> UnifiedTask: ...

    def amend_brief(self, task_id: str, **kwargs: Any) -> UnifiedTask: ...

    def propose_brief_change(
        self, task_id: str, patch: Mapping[str, Any], **kwargs: Any
    ) -> dict[str, Any]: ...

    def set_plan(
        self,
        task_id: str,
        steps: Sequence[PlanStep],
        *,
        mode: PlanMode | None = None,
        actor: TaskActor = TaskActor.MODEL,
        reason: str = "",
    ) -> UnifiedTask: ...

    def ready_steps(self, task_id: str) -> list[PlanStep]: ...

    def start_step(self, task_id: str, step_id: str, **kwargs: Any) -> UnifiedTask: ...

    def advance_step(
        self, task_id: str, step_id: str, result: str, **kwargs: Any
    ) -> UnifiedTask: ...

    def fail_step(self, task_id: str, step_id: str, reason: str) -> UnifiedTask: ...

    def replan(self, task_id: str, steps: Sequence[PlanStep], **kwargs: Any) -> UnifiedTask: ...

    def pause(self, task_id: str, **kwargs: Any) -> UnifiedTask: ...

    def resume(self, task_id: str, **kwargs: Any) -> UnifiedTask: ...

    def cancel(self, task_id: str, **kwargs: Any) -> UnifiedTask: ...

    def archive(self, task_id: str, **kwargs: Any) -> UnifiedTask: ...

    def complete(
        self, task_id: str, verification: TaskVerification, **kwargs: Any
    ) -> UnifiedTask: ...

    def baseline_snapshot_for(self, task_id: str) -> Mapping[str, str | None] | None: ...

    def record_session_events(self, task_id: str, events: Sequence[Any]) -> None: ...

    def execution_evidence_for(self, task_id: str, deliverable_path: str) -> ExecutionEvidence: ...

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
    ) -> TaskVerification: ...

    def set_run_state(self, task_id: str, state: str, *, reason: str = "") -> UnifiedTask: ...

    def dispatch_watermark(self, task_id: str, action_prefix: str) -> int | None: ...

    def has_any_dispatch(self, task_id: str) -> bool: ...

    def first_execution_block_reason(self, task_id: str) -> str | None: ...

    def reject_brief_change(
        self,
        task_id: str,
        *,
        actor: TaskActor = TaskActor.USER,
        reason: str = "",
        expected_proposal_hash: str | None = None,
    ) -> UnifiedTask: ...

    def set_notify_state(self, task_id: str, state: str, *, reason: str = "") -> UnifiedTask: ...

    def set_settlement_pending(
        self, task_id: str, pending: bool, *, reason: str = ""
    ) -> UnifiedTask: ...

    def propose_autonomy(self, task_id: str, direction: str, **kwargs: Any) -> UnifiedTask: ...

    def set_autonomy(self, task_id: str, **kwargs: Any) -> UnifiedTask: ...
