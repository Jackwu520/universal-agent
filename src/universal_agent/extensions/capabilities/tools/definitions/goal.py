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

from pydantic import BaseModel, Field

from universal_agent.agent.kernel.exceptions.errors import AgentError
from universal_agent.agent.kernel.types.goal import Goal, GoalAction, GoalService
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.security.policy.permission import DangerLevel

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
    action: Literal["create", "edit", "pause", "resume", "complete", "block", "clear"] = Field(
        description=(
            "create 立新目标；edit 改目标或轮数；pause/resume 暂停与恢复；"
            "complete 目标达成；block 卡在外部条件上；clear 目标作废或用户换了话题"
        )
    )
    objective: str | None = Field(
        default=None,
        max_length=2_000,
        description='目标原文，一句话说清"做完的标志是什么"。create / edit 用。',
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
    return f"核验：{label}{reason}"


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
            goal = service.apply(
                GoalAction(args.action),
                objective=args.objective,
                max_rounds=args.max_rounds,
                blocker=args.reason,
                revision=args.revision,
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
            description=(
                "维护当前目标。create 只在用户给出**跨多轮、有明确完成标志**的长任务时用；"
                "做完用 complete；卡在外部条件上用 block 并说明原因；"
                "**用户换了话题、说不做这件事了、或目标已作废时用 clear**——"
                "不清掉的话，旧目标会一直拖住后续对话。"
                "create 之外的 action 都必须带 revision（先 get_goal）。"
                '常驻的"这次要做什么"用这个，分几步用 todo_write，两者不重复。'
            ),
            args_model=UpdateGoalArgs,
            handler=update_goal,
            danger=DangerLevel.READ,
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
