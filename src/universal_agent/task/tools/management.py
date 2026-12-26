"""统一任务管理与规划工具。

工具层只通过 `ToolContext.services["unified_task"]` 拿到服务，不 import runtime 实现。
所有写操作默认以 MODEL 身份执行：可以创建轻量任务、写/改执行计划、推进自己的步骤、
提议自主方向；不能改用户任务书、验收条件、启用自主执行或声明核验通过。
MODEL 写操作只能作用于主会话为当前会话的任务（F-17）；只读 list/get/ready 保留全局可见。
R08 起 `task_propose_brief_change` 只能把自然语言变更登记为 MODEL 候选提案，
正式生效只走可信用户的 PATCH /tasks/{id}/brief，模型工具没有该入口。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Literal, cast

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.kernel.goal import (
    AcceptanceCondition,
    AcceptanceKind,
)
from universal_agent.kernel.task import (
    PlanMode,
    PlanStep,
    TaskActor,
    TaskVerification,
    UnifiedTask,
    UnifiedTaskService,
)
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.task.rounds import cancel_unified_task
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)


class TaskManageArgs(BaseModel):
    action: Literal[
        "list",
        "get",
        "create",
        "pause",
        "resume",
        "cancel",
        "archive",
        "bind_session",
        "declare_complete",
        "propose_autonomy",
    ]
    task_id: str = ""
    name: str = ""
    objective: str = ""
    reason: str = ""
    session_id: str = ""
    direction: str = ""


class TaskPlanArgs(BaseModel):
    task_id: str
    action: Literal["set", "ready", "start", "advance", "fail", "replan"] = "ready"
    mode: Literal["direct", "lightweight", "dag"] | None = None
    step_id: str = ""
    title: str = ""
    depends_on: list[str] = Field(default_factory=list)
    steps: list[dict[str, Any]] = Field(default_factory=list)
    result: str = ""
    reason: str = ""


class TaskProposeBriefChangeArgs(BaseModel):
    """把明确的用户变更诉求登记为候选提案；字段为补丁，None 表示不改该项。"""

    task_id: str = ""
    objective: str | None = None
    requirements: list[str] | None = None
    constraints: list[str] | None = None
    deliverables: list[str] | None = None
    acceptance: list[dict[str, Any]] | None = None
    reason: str = ""
    # 触发该诉求的真实用户消息序号；模型不得编造，服务层会核验。
    source_event_seq: int = Field(ge=0)
    expected_revision: int | None = None


def _service(ctx: ToolContext) -> UnifiedTaskService | None:
    value = ctx.services.get("unified_task")
    if not isinstance(value, UnifiedTaskService):
        return None
    return value


def _fail(message: str, *, forbidden: bool = False) -> ToolOutcome:
    return ToolOutcome(
        content=message,
        is_error=True,
        code=str(ErrorCode.TOOL_DENIED if forbidden else ErrorCode.TOOL_FAILED),
    )


_TASK_RESULT_CLIP = 240


def _clip(text: str, limit: int = _TASK_RESULT_CLIP) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _render(task: UnifiedTask) -> JsonValue:
    dump: dict[str, Any] = task.model_dump(mode="json")
    return cast(
        JsonValue,
        {
            "id": dump["id"],
            "name": dump["name"],
            "status": dump["status"],
            "category": dump["category"],
            "brief_revision": dump["brief"]["revision"],
            "plan": {
                "mode": dump["plan"]["mode"],
                "revision": dump["plan"]["revision"],
                "steps": [
                    {
                        "id": s["id"],
                        "status": s["status"],
                        "depends_on": s["depends_on"],
                        "result": _clip(s["result"] or ""),
                        "declared_result": _clip(s["declared_result"] or ""),
                        "failure": _clip(s["failure"] or ""),
                    }
                    for s in dump["plan"]["steps"]
                ],
            },
            "stage_results": [_clip(str(item)) for item in dump["stage_results"][-20:]],
            "progress": dump["progress"],
            "primary_session": dump["links"]["primary_session_id"],
            "authorization_ref": dump["links"]["authorization_ref"],
            "verified": None if dump["verification"] is None else dump["verification"]["verified"],
        },
    )


def _state_hint(service: UnifiedTaskService, session_id: str) -> str:
    """失败时给出可执行状态，减少模型重复 list/get 的无效请求。"""
    task = service.current_for_session(session_id)
    if task is None:
        return "当前会话没有活动统一任务"
    ready = service.ready_steps(task.id)
    steps = "、".join(step.id for step in ready) or "无"
    return (
        f"当前任务 {task.id}（{task.status.value}），可执行步骤：{steps}，"
        f"阻塞：{task.failures[-1] if task.failures else '无'}"
    )


def _other_session(
    service: UnifiedTaskService, task_id: str, session_id: str
) -> ToolOutcome | None:
    """模型写操作只能作用于主会话为当前会话的任务（F-17）。

    任务不存在时返回 None，交由后续服务调用给出既有 TASK_NOT_FOUND 语义。
    只读查询（list/get/ready）不走此检查，保留全局可见。
    """
    task = service.get(task_id)
    if task is None or task.links.primary_session_id == session_id:
        return None
    return _fail(
        f"task {task_id!r} belongs to another session；{_state_hint(service, session_id)}",
        forbidden=True,
    )


def _evidence(raw: object) -> tuple[AcceptanceCondition, ...]:
    """解析模型提议的步骤证据：只允许文件型条件。

    `command_exit_zero` 只能来自用户/可信入口设定的权威目标验收（GoalAcceptance），
    模型不能在计划步骤证据里定义可执行命令；遇到即拒绝（抛错由工具层转成失败回显）。
    """
    result: list[AcceptanceCondition] = []
    for item in cast(list[Any], raw or []):
        if not isinstance(item, dict):
            continue
        kind_value = str(item.get("kind") or AcceptanceKind.FILE_EXISTS.value)
        try:
            kind = AcceptanceKind(kind_value)
        except ValueError:
            continue
        if kind is AcceptanceKind.COMMAND_EXIT_ZERO:
            raise ValueError(
                "模型不能定义命令型验收证据（command_exit_zero）："
                "命令型验收只能由用户/可信入口设定权威目标验收；步骤证据只支持文件型条件"
            )
        path = str(item.get("path") or "")
        if not path:
            continue
        value = item.get("value")
        result.append(
            AcceptanceCondition(kind=kind, path=path, value=None if value is None else str(value))
        )
    return tuple(result)


def build_unified_task_tools() -> list[ToolDefinition]:
    async def task_manage(ctx: ToolContext, args: TaskManageArgs) -> ToolOutcome:
        service = _service(ctx)
        if service is None:
            return _fail("unified task service is not available in this context")
        action = str(args.action)
        current = service.current_for_session(ctx.session_id)
        task_id = args.task_id or (current.id if current is not None else "")
        try:
            if action == "list":
                tasks = service.list_tasks()
                return ToolOutcome(
                    content=f"tasks: {len(tasks)}",
                    value=cast(JsonValue, {"tasks": [_render(task) for task in tasks]}),
                )
            if action == "get":
                task = service.get(task_id)
                if task is None:
                    return _fail(f"no task {task_id!r}")
                return ToolOutcome(content=f"task {task.id}", value=_render(task))
            if action == "create":
                task = service.create(
                    args.task_id or args.name,
                    args.name or args.task_id or "model-task",
                    args.objective,
                    actor=TaskActor.MODEL,
                    session_id=ctx.session_id,
                )
                return ToolOutcome(content=f"created {task.id}", value=_render(task))
            denied = _other_session(service, task_id, ctx.session_id)
            if denied is not None:
                return denied
            if action == "bind_session":
                if args.session_id != ctx.session_id:
                    return _fail(
                        f"model cannot bind task {task_id!r} to another session；"
                        f"{_state_hint(service, ctx.session_id)}",
                        forbidden=True,
                    )
                task = service.bind_session(task_id, args.session_id)
                return ToolOutcome(content=f"bound {task.id}", value=_render(task))
            if action == "pause":
                task = service.pause(
                    task_id,
                    actor=TaskActor.MODEL,
                    reason=args.reason,
                    session_id=ctx.session_id,
                )
                return ToolOutcome(content=f"paused {task.id}", value=_render(task))
            if action == "resume":
                task = service.resume(task_id, actor=TaskActor.MODEL, session_id=ctx.session_id)
                return ToolOutcome(content=f"resumed {task.id}", value=_render(task))
            if action == "cancel":
                # 与 HTTP/心跳/编排取消共用唯一取消链（业务取消 + 异步权限/审批/子代理结算）；
                # 工具上下文的最小服务袋未装配 approvals 时结算自动跳过。
                runtime = SimpleNamespace(
                    unified_tasks=service,
                    approvals=ctx.services.get("approvals"),
                    subagent_runs=ctx.services.get("subagent_runs"),
                )
                task, _settlement = await cancel_unified_task(
                    runtime,
                    task_id,
                    actor=TaskActor.MODEL,
                    reason=args.reason,
                    session_id=ctx.session_id,
                )
                return ToolOutcome(content=f"cancelled {task.id}", value=_render(task))
            if action == "archive":
                task = service.archive(task_id, actor=TaskActor.MODEL, session_id=ctx.session_id)
                return ToolOutcome(content=f"archived {task.id}", value=_render(task))
            if action == "declare_complete":
                # 模型只能声明；verified 由核验器/用户决定，工具不暴露这个开关。
                verification = TaskVerification(verified=False, reason=args.reason)
                task = service.complete(
                    task_id,
                    verification,
                    actor=TaskActor.MODEL,
                    session_id=ctx.session_id,
                )
                return ToolOutcome(content=f"declared {task.id}", value=_render(task))
            if action == "propose_autonomy":
                task = service.propose_autonomy(
                    task_id,
                    args.direction,
                    actor=TaskActor.MODEL,
                    session_id=ctx.session_id,
                )
                return ToolOutcome(content=f"proposed {task.id}", value=_render(task))
        except ValueError as exc:
            forbidden = getattr(exc, "code", "") in {
                "TASK_FORBIDDEN",
                "TASK_ARCHIVED",
                "TASK_CANCELLED",
            }
            return _fail(f"{exc}；{_state_hint(service, ctx.session_id)}", forbidden=forbidden)
        return _fail(f"unsupported action {action!r}")

    async def task_plan(ctx: ToolContext, args: TaskPlanArgs) -> ToolOutcome:
        service = _service(ctx)
        if service is None:
            return _fail("unified task service is not available in this context")
        action = str(args.action)
        current = service.current_for_session(ctx.session_id)
        task_id = args.task_id or (current.id if current is not None else "")
        if action != "ready":
            denied = _other_session(service, task_id, ctx.session_id)
            if denied is not None:
                return denied
        try:
            if action == "ready":
                ready = service.ready_steps(task_id)
                return ToolOutcome(
                    content=f"ready: {len(ready)}",
                    value=cast(
                        JsonValue,
                        {"steps": [step.model_dump(mode="json") for step in ready]},
                    ),
                )
            if action in ("set", "replan"):
                mode = PlanMode(args.mode) if args.mode else None
                steps = tuple(
                    PlanStep(
                        id=str(step["id"]),
                        title=str(step.get("title") or step["id"]),
                        depends_on=tuple(
                            str(dep) for dep in cast(list[Any], step.get("depends_on", []))
                        ),
                        evidence=_evidence(step.get("evidence", [])),
                        resource=(
                            None if step.get("resource") is None else str(step.get("resource"))
                        ),
                    )
                    for step in args.steps
                )
                task = (
                    service.set_plan(task_id, steps, mode=mode)
                    if action == "set"
                    else service.replan(task_id, steps, mode=mode)
                )
                return ToolOutcome(content=f"plan {action} {task.id}", value=_render(task))
            if action == "start":
                task = service.start_step(task_id, args.step_id, session_id=ctx.session_id)
                return ToolOutcome(content=f"started {args.step_id}", value=_render(task))
            if action == "advance":
                # 模型只能声明步骤完成，不能自证：service 以 actor=MODEL 记录声明，
                # 步骤保持 RUNNING，真正的 DONE 由 advance_from_evidence 读工作区裁决。
                task = service.advance_step(
                    task_id, args.step_id, args.result, actor=TaskActor.MODEL
                )
                return ToolOutcome(content=f"declared {args.step_id}", value=_render(task))
            if action == "fail":
                task = service.fail_step(task_id, args.step_id, args.reason or "failed")
                return ToolOutcome(content=f"failed {args.step_id}", value=_render(task))
        except ValueError as exc:
            return _fail(f"{exc}；{_state_hint(service, ctx.session_id)}")
        return _fail(f"unsupported action {action!r}")

    async def task_propose_brief_change(
        ctx: ToolContext, args: TaskProposeBriefChangeArgs
    ) -> ToolOutcome:
        """候选提案入口：只写 MODEL 提案，绝不调用 amend_brief 的 USER 路径。"""
        service = _service(ctx)
        if service is None:
            return _fail("unified task service is not available in this context")
        current = service.current_for_session(ctx.session_id)
        task_id = args.task_id or (current.id if current is not None else "")
        denied = _other_session(service, task_id, ctx.session_id)
        if denied is not None:
            return denied
        patch: dict[str, Any] = {}
        for key in ("objective", "requirements", "constraints", "deliverables", "acceptance"):
            value = getattr(args, key)
            if value is not None:
                patch[key] = [dict(item) for item in value] if key == "acceptance" else value
        try:
            proposal = service.propose_brief_change(
                task_id,
                patch,
                reason=args.reason,
                source_event_seq=args.source_event_seq,
                expected_revision=args.expected_revision,
                session_id=ctx.session_id,
            )
        except ValueError as exc:
            forbidden = getattr(exc, "code", "") in {
                "TASK_FORBIDDEN",
                "TASK_SOURCE_EVENT_INVALID",
                "TASK_PROPOSAL_TAMPERED",
            }
            return _fail(f"{exc}；{_state_hint(service, ctx.session_id)}", forbidden=forbidden)
        needs_confirm = bool(proposal.get("needs_confirm"))
        if needs_confirm:
            suffix = (
                f"；需用户确认：请用 PATCH /tasks/{task_id}/brief，reason 填 "
                f'"CONFIRM:{proposal["confirm_token"]}"'
            )
        else:
            suffix = "；待用户通过 PATCH 确认后方可生效"
        return ToolOutcome(
            content=f"变更提案已登记于 {task_id}（未生效，版本不变）{suffix}",
            value=cast(JsonValue, {"proposal": proposal, "needs_confirm": needs_confirm}),
        )

    return [
        ToolDefinition(
            name="task_propose_brief_change",
            description=(
                "把用户明确要求的正式变更（'正式改成/输出改为/旧方案作废'）登记为候选提案："
                "objective/requirements/constraints/deliverables/acceptance 为补丁，"
                "source_event_seq 为触发该诉求的真实用户消息 seq；纯查询/继续/讨论/假设不要调用。"
                "只写提案，不提升版本；须用户经 PATCH /tasks/{id}/brief 确认才生效，"
                "歧义/削弱验收/安全授权修改会返回 confirm_token 要求显式确认。"
            ),
            args_model=TaskProposeBriefChangeArgs,
            handler=task_propose_brief_change,
            danger=DangerLevel.WRITE,
            priority=18,
            category="planning",
            # 有关联正式任务时提示里会点名本工具；常驻以保证提示与工具同时可用。
            always_visible=True,
        ),
        ToolDefinition(
            name="task_manage",
            description=(
                "统一任务管理：列出/查看任务、创建轻量任务、绑定主会话、暂停/恢复/取消/归档、"
                "声明完成或提议自主探索方向。get 会返回近期 stage_results 与步骤结果，"
                "可按需取回超过策略提示上限的前置结论。模型不能修改用户任务书与验收条件，"
                "声明完成也不等于核验通过。"
            ),
            args_model=TaskManageArgs,
            handler=task_manage,
            danger=DangerLevel.WRITE,
            priority=16,
            category="planning",
            # 按需发现：任务管理属"当前任务已加载"类别，有任务时按需加载，不全局常驻。
            always_visible=False,
        ),
        ToolDefinition(
            name="task_plan",
            description=(
                "渐进式规划：为任务设置轻量计划或依赖图、查看可执行步骤、开始/推进/失败/局部重规划。"
                "简单任务不必调用；复杂任务才需要拆步骤。依赖环与无效引用会被拒绝。"
            ),
            args_model=TaskPlanArgs,
            handler=task_plan,
            danger=DangerLevel.WRITE,
            priority=17,
            category="planning",
            # 按需发现：渐进式规划是复杂任务才用的能力，tool_search 索引。
            always_visible=False,
        ),
    ]
