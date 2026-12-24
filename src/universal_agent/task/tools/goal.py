"""`get_goal` / `update_goal`：把"这次到底要做什么"变成会话状态。

为什么不是一段写在 system prompt 里的目标描述：prompt 每轮重建，一段会跟着上下文
一起被压缩、被改写；而目标是**事实**，必须能跨压缩、跨重启、跨导出存活。

为什么平时不把目标原文塞进 prompt：这就是"我说换话题，它还在讲老主题"的成因。
目标只在两处出现——模型主动 `get_goal` 读，以及 system prompt 里一行**不含原文**的
存在性提示（见 `prompt.py` 的 `goal_note`）。用户换话题时清掉它，旧话题不会自己爬回来。

`update_goal` 为什么要带 `revision`：模型可能在同一个 turn 里连续改两次目标，
第二次用的还是第一次读到的视图。没有修订号，后一次会静默覆盖前一次，
而两次都返回"成功"——这是最难查的一类状态 bug。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from universal_agent.kernel.errors import AgentError
from universal_agent.kernel.goal import (
    MODEL_APPROVED_ACCEPTANCE_SOURCE,
    AcceptanceCondition,
    AcceptanceKind,
    Goal,
    GoalAction,
    GoalOrigin,
    GoalService,
)
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

_ACTION_LABEL: dict[str, str] = {
    "create": "已创建",
    "edit": "已修改",
    "pause": "已暂停",
    "resume": "已恢复",
    "complete": "已完成",
    "block": "已标记为阻塞",
    "clear": "已清除",
}


class UpdateGoalArgs(BaseModel):
    # 未知字段直接拒绝：模型不能夹带 verification / source / acceptance_approved 等权威字段绕过边界。
    model_config = ConfigDict(extra="forbid")

    action: Literal["create", "edit", "pause", "resume", "complete", "block", "clear"] = Field(
        description=(
            "create 立新目标（可带 acceptance 经审批提议 command_exit_zero 验收条件，"
            "否则完成后只能等待人工确认）；"
            "edit 可调整轮数预算，或在目标尚无任何验收条件时经审批补上 command_exit_zero；"
            "pause/resume 暂停与恢复；"
            "complete 声明目标达成（系统会按权威验收条件独立核验）；"
            "block 卡在外部条件上；clear 仅可清除你自己创建且未完成、无验收条件的目标"
        )
    )
    objective: str | None = Field(
        default=None,
        max_length=2_000,
        description=(
            '目标原文，一句话说清"做完的标志是什么"。仅 create 用；'
            "模型不能通过 edit 修改目标原文或已有验收条件。"
        ),
    )
    acceptance: list[AcceptanceCondition] | None = Field(
        default=None,
        description=(
            "可选的命令型验收条件：仅 create，或 edit 且当前目标没有任何验收条件时可用。"
            "只能 command_exit_zero（必须带 command，可带 timeout_s，path 为相对工作区目录，"
            '通常 "."）；批准后会写入目标，完成时由核验器自动执行，退出码为 0 视为达成。'
            "文件类条件只能由用户/API 设定。"
        ),
    )
    max_rounds: int | None = Field(
        default=None,
        ge=1,
        le=1_000,
        description=(
            "续跑轮数上限，默认 256。create / edit 用。"
            "仅当本服务运行时，后台任务驱动才会按这个上限为 active 目标自动续跑"
            "（一轮一个 turn）；轮次用尽仍未完成会被标记为 blocked。"
        ),
    )
    reason: str | None = Field(
        default=None, max_length=500, description="block 的外部原因：卡在什么条件上。"
    )
    revision: int | None = Field(
        default=None,
        ge=1,
        description="当前目标的修订号，必须是从 get_goal 读到的那个。除 create 外都需要。",
    )

    @model_validator(mode="after")
    def _check_acceptance(self) -> UpdateGoalArgs:
        """参数层先挡住非法提议：非法参数不会走到审批（执行器先校验再判定危险等级）。"""
        if self.acceptance is None:
            return self
        if self.action not in ("create", "edit"):
            raise ValueError("只有 create/edit 可以携带 acceptance（验收条件）")
        if not self.acceptance:
            raise ValueError("acceptance 不能为空：至少需要一条 command_exit_zero 验收条件")
        for condition in self.acceptance:
            if condition.kind is not AcceptanceKind.COMMAND_EXIT_ZERO:
                raise ValueError(
                    "模型只能经审批设定 command_exit_zero 命令型验收条件，"
                    "文件类条件只能由用户/API 设定"
                )
        return self


def _render_verification(goal: Goal) -> str:
    verification = goal.verification
    if verification is None:
        return "核验：尚未核验（complete 只是完成声明，不代表已通过核验）"
    label = {
        "declared": "declared（模型声明完成，尚未经独立核验）",
        "verified": "verified（已通过独立核验）",
        "unverified": "unverified（核验未通过或无法确定性核验）",
    }.get(verification.state.value, verification.state.value)
    reason = f"；原因：{verification.reason}" if verification.reason else ""
    source = f"；来源：{verification.source.value}"
    return f"核验：{label}{reason}{source}"


def _render_acceptance(goal: Goal) -> str:
    """权威验收条件如实展示：模型据此知道完成会被按什么条件核验，不能自行改动。"""
    acceptance = goal.acceptance
    if acceptance is None or not acceptance.conditions:
        return "验收条件：未提供（没有可信的可自动核验依据，完成后只能等待人工确认）"
    parts: list[str] = []
    for index, condition in enumerate(acceptance.conditions, 1):
        if condition.kind.value == "file_exists":
            parts.append(f"{index}. 文件存在：{condition.path}")
        elif condition.kind.value == "file_equals":
            parts.append(f"{index}. 文件内容完全匹配 {condition.path} = {condition.value!r}")
        elif condition.kind.value == "command_exit_zero":
            timeout_s = condition.timeout_s or 120
            parts.append(
                f"{index}. 命令退出码为 0：{condition.command}"
                f"（cwd {condition.path}，超时 {timeout_s}s）"
            )
        else:
            parts.append(f"{index}. 文件包含必要内容 {condition.path} ⊇ {condition.value!r}")
    return f"验收条件（来源 {acceptance.source}，v{acceptance.version}）：" + "；".join(parts)


def _render(goal: Goal | None) -> str:
    if goal is None:
        return "当前没有目标。"
    lines = [
        f"目标：{goal.objective}",
        f"状态：{goal.phase}（修订 {goal.revision}）",
        f"goal_id：{goal.id}",
        # 数字是真实的轮次计数：仅服务运行时，后台任务驱动会为 active 目标自动续跑。
        # 但不要写成"我已经在后台继续"——是否继续由运行时决定，不是模型的一句话。
        f"续跑：已开始 {goal.rounds_started}/{goal.max_rounds} 轮"
        "（仅服务运行时，后台任务驱动会继续推进 active 目标；达到上限或阻塞即停）",
        # 完成声明 ≠ 已验证：必须把核验结论如实告诉模型，避免它把 declared 当 verified。
        _render_acceptance(goal),
        _render_verification(goal),
    ]
    if goal.blocker:
        lines.append(f"阻塞原因：{goal.blocker}")
    return "\n".join(lines)


def _service(ctx: ToolContext) -> GoalService | None:
    """从服务表里取目标服务。

    `type-abstract` 那条 ignore 是必要的：`GoalService` 是 runtime_checkable 的
    Protocol，`ctx.optional` 只用它做一次 `isinstance`，从来不会实例化它。
    mypy 把"把抽象类当值传"一律报错，这里恰好是它不该管的情形。
    """
    return ctx.optional("goal", GoalService)  # type: ignore[type-abstract]


def _update_goal_danger(arguments: dict[str, JsonValue]) -> DangerLevel:
    """按参数细化危险等级：携带 acceptance 的 update_goal 必须走审批（DESTRUCTIVE → R4）。

    普通 update_goal 不改危险等级（仍 READ，不弹审批卡）；只有带非空 acceptance 时
    抬到 DESTRUCTIVE，由执行器经统一授权判定为 R4 逐次确认。静态 `danger` 仍是 READ。
    """
    if arguments.get("acceptance"):
        return DangerLevel.DESTRUCTIVE
    return DangerLevel.READ


def build_goal_tools() -> list[ToolDefinition]:
    async def get_goal(ctx: ToolContext, args: BaseModel) -> ToolOutcome:
        service = _service(ctx)
        if service is None:
            return _unavailable()
        goal = service.get()
        return ToolOutcome(
            content=_render(goal),
            value={"goal": goal.model_dump(mode="json") if goal is not None else None},
        )

    async def update_goal(ctx: ToolContext, args: UpdateGoalArgs) -> ToolOutcome:
        service = _service(ctx)
        if service is None:
            return _unavailable()
        try:
            # 模型身份显式落为 MODEL：即使这里被复用到别的入口也不会获得用户权限。
            if args.acceptance is not None:
                # 能拿到 acceptance 说明执行器已完成 R4 审批（handler 在审批之后才运行）；
                # 模型不能传 acceptance_approved（不在 UpdateGoalArgs 里，extra=forbid 拒绝）。
                goal = service.apply(
                    GoalAction(args.action),
                    objective=args.objective,
                    max_rounds=args.max_rounds,
                    blocker=args.reason,
                    revision=args.revision,
                    acceptance=args.acceptance,
                    acceptance_source=MODEL_APPROVED_ACCEPTANCE_SOURCE,
                    acceptance_note="经用户审批，由 update_goal 添加的命令型验收条件",
                    acceptance_approved=True,
                    author=GoalOrigin.MODEL,
                    turn=ctx.turn,
                    step=ctx.step,
                )
            else:
                goal = service.apply(
                    GoalAction(args.action),
                    objective=args.objective,
                    max_rounds=args.max_rounds,
                    blocker=args.reason,
                    revision=args.revision,
                    author=GoalOrigin.MODEL,
                    turn=ctx.turn,
                    step=ctx.step,
                )
        except AgentError as exc:
            # 失败也要把"现在是什么状态"带上：模型下一步通常就是重试，
            # 让它再花一次调用去 get_goal 纯属浪费一步。
            return ToolOutcome(
                content=f"{exc.message}\n\n{_render(service.get())}",
                is_error=True,
                code=str(exc.code),
                value={"error": exc.to_json()},
            )
        label = _ACTION_LABEL[args.action]
        return ToolOutcome(
            content=f"{label}。\n{_render(goal)}",
            value={"goal": goal.model_dump(mode="json") if goal is not None else None},
        )

    return [
        ToolDefinition(
            name="get_goal",
            priority=4,
            category="goal",
            always_visible=True,
            description=(
                "读当前目标（跨多轮的长任务用什么算做完）。目标不在提示词里，"
                '需要确认"现在到底在做什么"时读一次。返回里带 revision，改之前必须先读它。'
            ),
            args_model=_NoArgs,
            handler=get_goal,
            danger=DangerLevel.READ,
            # 只读会话状态：并发读没有副作用，允许同批并行。
            concurrency_safe=True,
            timeout_s=10.0,
        ),
        ToolDefinition(
            name="update_goal",
            priority=5,
            category="goal",
            # 常驻：紧预算下也必须能收尾正式 Goal（真实模型验收 s1 回归）。
            # 计划要求"保证必要的任务管理可达"——update_goal 是目标收尾的唯一入口。
            always_visible=True,
            description=(
                "维护当前目标。create 仅用于跨多轮且有明确完成标志的长任务；"
                "complete 只是声明，系统按权威验收条件独立核验；block 需说明外部原因。"
                "不能改用户目标原文或已有验收条件；仅在 create 或目标尚无验收条件时可经审批"
                "提议 command_exit_zero 验收条件（审批卡会展示命令）。"
                "不能清用户目标或已完成/未核验目标（换话题请提示 /goal clear）。"
                "除 create 外都要先 get_goal 取 revision。分几步用 todo_write，两者不重复。"
            ),
            args_model=UpdateGoalArgs,
            handler=update_goal,
            danger=DangerLevel.READ,
            danger_when=_update_goal_danger,
            # 状态机是 CAS 的，但同批并行两条会有一条拿到过期修订号并失败——那是对的，
            # 但要串行才能在模型看来像"排队"而不是"随机失败"。
            concurrency_safe=False,
            timeout_s=10.0,
        ),
    ]


class _NoArgs(BaseModel):
    """`get_goal` 不需要参数；但 `args_model` 不能为空，否则 schema 里没有 type。"""


def _unavailable() -> ToolOutcome:
    return ToolOutcome(
        content="目标服务没有装配（这个 Agent 没有 goal 能力）。直接把要做的事写进回复里。",
        is_error=True,
        code="GOAL_INVALID",
    )


__all__ = ["UpdateGoalArgs", "build_goal_tools"]
