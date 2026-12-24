"""`plan_mode` / `submit_plan`：规划模式开关与计划提交（P1-B）。

为什么需要规划模式：模型在动手改文件前先把方案说清楚，用户批准后才落成任务 DAG 并
恢复写/执行能力。状态是会话事件（`plan/mode`），不是内存标志——重启/导出/重放都能
推出同一个开关状态；执行前闸门在 `bootstrap/runtime_support.py::_turn_deps` 的
`validity_guard` 里按这个投影拒绝写/执行类工具（本模块只提供纯判定函数）。

为什么 `submit_plan` 静态 `danger=DESTRUCTIVE`：提交计划意味着"批准后允许按计划
写/执行"，必须走 R4 强制逐次确认（默认 ALLOW 也弹、`must_confirm=True`、不记忆）。
执行器在 handler 之前完成审批：handler 能运行就代表用户已批准，不需要在 handler 里
再等审批；模型也不能传任何"已批准"标记（参数模型 `extra="forbid"`）。

本模块只依赖 tool/kernel/security/model 与 pydantic：服务实现经 `ctx.services` 注入
（bootstrap 装配 `plan_mode` / `submit_plan`），工具本身不 import 运行时。
"""

from __future__ import annotations

import re
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

# 规划模式放行的显式名称白名单（与 READ 静态危险等级的工具一起放行）。
# 写入/执行类工具（write_file / edit_file / delete_path / shell / exec_argv /
# propose_patch / apply_change / revert_change / task / session_send 等）不在其中，
# 静态 danger 也不是 READ，于是在执行前闸门被拒。
PLAN_MODE_ALLOWED_TOOL_NAMES: frozenset[str] = frozenset(
    {"plan_mode", "submit_plan", "ask_user", "todo_write", "task_plan", "task_status"}
)

PLAN_MODE_BLOCK_MESSAGE = (
    "当前处于规划模式（plan_mode）：写/执行类工具已禁用。"
    '请用 submit_plan 提交计划待用户批准，或用 plan_mode(action="exit") 退出规划模式。'
)


def tool_allowed_in_plan_mode(tool_name: str, danger: DangerLevel | None) -> bool:
    """规划模式闸门的放行判定（纯函数，供执行器 validity_guard 单测）。

    放行：显式白名单 + 静态危险等级为 READ 的工具（`definition.danger is READ`）；
    其余（含未知工具）一律拒绝。注意 `danger` 传的是工具定义的**静态** danger，
    不是按参数降级后的 `danger_when`——规划模式不做按参数放行的特例。
    """
    if tool_name in PLAN_MODE_ALLOWED_TOOL_NAMES:
        return True
    return danger is DangerLevel.READ


@runtime_checkable
class PlanModeControl(Protocol):
    """会话规划模式控制（bootstrap 装配；状态来自会话事件的 `plan/mode` 投影）。"""

    def enabled(self) -> bool: ...

    async def set_enabled(self, enabled: bool) -> bool:
        """写 `plan/mode` 事件并 flush，返回新状态。"""
        ...


@runtime_checkable
class SubmitPlanService(Protocol):
    """计划落地服务：批准后写入当前统一任务 DAG（若有活动任务）并退出规划模式。"""

    async def submit(
        self, *, session_id: str, summary: str, steps: list[dict[str, Any]]
    ) -> dict[str, Any]: ...


class PlanModeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["enter", "exit", "status"] = Field(
        default="status",
        description="enter 进入规划模式；exit 退出恢复写/执行；status 查询当前状态（默认）",
    )


_STEP_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class PlanStepProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(
        default="",
        max_length=64,
        description="步骤 id（可省略，自动生成 s1..sN；显式给出时 1..64 位字母/数字/下划线/连字符）",
    )
    title: str = Field(min_length=1, max_length=200, description="步骤标题（要做什么）")
    depends_on: list[str] = Field(
        default_factory=list, description="前置步骤 id 列表（必须引用同一计划内已给出的 id）"
    )

    @model_validator(mode="after")
    def _check_id(self) -> PlanStepProposal:
        if self.id and _STEP_ID_PATTERN.fullmatch(self.id) is None:
            raise ValueError("步骤 id 只能由字母、数字、下划线、连字符组成（1..64 位）")
        return self


class SubmitPlanArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str = Field(
        min_length=1, max_length=2000, description="计划摘要：要做什么、为什么、验收口径"
    )
    steps: list[PlanStepProposal] = Field(
        min_length=1, max_length=30, description="执行步骤（1–30 步）；每项 id/title/depends_on"
    )

    @model_validator(mode="after")
    def _resolve_steps(self) -> SubmitPlanArgs:
        # 省略 id 时按位置补 s1..sN；补完后再校验唯一性、未知依赖与自依赖。
        resolved: list[PlanStepProposal] = []
        for index, step in enumerate(self.steps, start=1):
            resolved.append(step.model_copy(update={"id": f"s{index}"}) if not step.id else step)
        ids = [step.id for step in resolved]
        duplicates = sorted({step_id for step_id in ids if ids.count(step_id) > 1})
        if duplicates:
            raise ValueError(f"步骤 id 不能重复：{', '.join(duplicates)}")
        known = set(ids)
        for step in resolved:
            if step.id in step.depends_on:
                raise ValueError(f"步骤 {step.id} 不能依赖自身")
            unknown = [dep for dep in step.depends_on if dep not in known]
            if unknown:
                raise ValueError(
                    f"步骤 {step.id} 的 depends_on 引用了不存在的步骤 id：{', '.join(unknown)}"
                )
        self.steps = resolved
        return self


def _plan_mode_danger(arguments: dict[str, JsonValue]) -> DangerLevel:
    """查询状态保持 READ；进入/退出是状态写操作，抬到 WRITE（仍不弹审批）。"""
    action = arguments.get("action", "status")
    return DangerLevel.READ if action == "status" else DangerLevel.WRITE


def _blocked(content: str) -> ToolOutcome:
    return ToolOutcome(content=content, is_error=True, code=str(ErrorCode.TOOL_BLOCKED))


def build_plan_mode_tools() -> list[ToolDefinition]:
    async def plan_mode(ctx: ToolContext, args: PlanModeArgs) -> ToolOutcome:
        # 子代理不能进入/退出规划模式：它没有独立审批通道，也不能借规划模式改变父会话。
        if ctx.services.get("is_subagent"):
            return _blocked("子代理不能使用规划模式；请在最终结论中说明计划与待确认问题")
        control = ctx.services.get("plan_mode")
        if not isinstance(control, PlanModeControl):
            return _blocked("规划模式服务没有装配（当前运行不支持规划模式）")
        if args.action == "enter":
            current = await control.set_enabled(True)
            return ToolOutcome(
                content=(
                    "规划模式已开启：写/执行类工具将被拒绝，可用 submit_plan 提交计划待用户批准，"
                    '或用 plan_mode(action="exit") 退出规划模式。'
                ),
                value={"enabled": bool(current)},
            )
        if args.action == "exit":
            current = await control.set_enabled(False)
            return ToolOutcome(
                content="已退出规划模式：写/执行类工具恢复可用。",
                value={"enabled": bool(current)},
            )
        current = control.enabled()
        return ToolOutcome(
            content=(
                "当前处于规划模式（plan_mode）：写/执行类工具已禁用；"
                '可用 submit_plan 提交计划待批准，或 plan_mode(action="exit") 退出。'
                if current
                else "当前不在规划模式。"
            ),
            value={"enabled": bool(current)},
        )

    async def submit_plan(ctx: ToolContext, args: SubmitPlanArgs) -> ToolOutcome:
        # 子代理不能直接提交计划给用户：只有主会话的审批卡才对应可信用户入口。
        if ctx.services.get("is_subagent"):
            return _blocked("子代理不能提交计划待用户审批；请在最终结论中说明计划")
        service = ctx.services.get("submit_plan")
        if not isinstance(service, SubmitPlanService):
            return _blocked("计划提交服务没有装配（当前运行不支持 submit_plan）")
        steps = [
            {"id": step.id, "title": step.title, "depends_on": list(step.depends_on)}
            for step in args.steps
        ]
        try:
            # 能到 handler 就说明执行器已完成 R4 审批（静态 danger=DESTRUCTIVE →
            # risk=R4、must_confirm=True）；这里不再、也不能自己判断"是否已批准"。
            result = await service.submit(
                session_id=ctx.session_id, summary=args.summary, steps=steps
            )
        except Exception as exc:  # 服务自身异常：如实报错，仍不退出规划模式
            return ToolOutcome(
                content=(
                    f"提交计划失败：{type(exc).__name__}: {exc}。"
                    '仍处于规划模式：请修正后重试，或用 plan_mode(action="exit") 退出。'
                ),
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
                value={"approved": True, "ok": False, "plan_mode": True},
            )
        if not bool(result.get("ok")):
            error = str(result.get("error") or "计划写入任务失败")
            return ToolOutcome(
                content=(
                    f"计划未被接受：{error}。"
                    "仍处于规划模式：请修正计划后重新 submit_plan，"
                    '或用 plan_mode(action="exit") 退出规划模式。'
                ),
                is_error=True,
                code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
                value={"approved": True, "ok": False, "plan_mode": True},
            )
        task_id_value = result.get("task_id")
        task_id = str(task_id_value) if task_id_value is not None else None
        count = result.get("steps")
        step_count = int(count) if isinstance(count, int) else len(steps)
        summary_value = result.get("summary")
        summary = str(summary_value) if isinstance(summary_value, str) else args.summary[:500]
        if task_id is not None:
            content = (
                f"执行计划已获批准并写入任务 {task_id} 的计划 DAG（{step_count} 步），"
                "已退出规划模式，可以开始执行。"
            )
        else:
            content = (
                f"执行计划已获批准（{step_count} 步），已退出规划模式；"
                "当前没有活动任务，未写入任务 DAG。"
            )
        value: dict[str, JsonValue] = {
            "approved": True,
            "ok": True,
            "task_id": task_id,
            "steps": step_count,
            "plan_mode": False,
            "summary": summary,
        }
        return ToolOutcome(content=content, value=value)

    return [
        ToolDefinition(
            name="plan_mode",
            priority=7,
            category="planning",
            always_visible=False,
            description=(
                "规划模式开关：进入后写/执行类工具在执行前被拒绝（只读与规划类工具仍可用）；"
                "用 submit_plan 提交计划待用户批准（批准后退出规划模式并写入任务 DAG），"
                '或 action="exit" 直接退出恢复写/执行。action 取 enter / exit / status（默认 status）。'
                "仅主会话可用（子代理禁用）。"
            ),
            args_model=PlanModeArgs,
            handler=plan_mode,
            danger=DangerLevel.READ,
            danger_when=_plan_mode_danger,
            concurrency_safe=False,
            timeout_s=15.0,
        ),
        ToolDefinition(
            name="submit_plan",
            priority=7,
            category="planning",
            always_visible=False,
            description=(
                "提交执行计划待用户批准（强制逐次确认）：批准后退出规划模式，并把计划写入"
                "当前统一任务的计划 DAG（若有活动任务）；拒绝则保持规划模式。"
                "summary 说明目标与验收口径；steps 为 1–30 步，每项含 id（可省略，自动生成 "
                "s1..sN）、title、depends_on（前置步骤 id；有依赖即按 DAG 排程）。"
                "仅主会话可用（子代理禁用）。"
            ),
            args_model=SubmitPlanArgs,
            handler=submit_plan,
            # R4：批准意味着允许按计划写/执行，必须逐次确认（默认 ALLOW 也弹，
            # must_confirm=True 不记忆）；不得降低为更低危险等级。
            danger=DangerLevel.DESTRUCTIVE,
            concurrency_safe=False,
            timeout_s=60.0,
        ),
    ]


__all__ = [
    "PLAN_MODE_ALLOWED_TOOL_NAMES",
    "PLAN_MODE_BLOCK_MESSAGE",
    "PlanModeArgs",
    "PlanModeControl",
    "PlanStepProposal",
    "SubmitPlanArgs",
    "SubmitPlanService",
    "build_plan_mode_tools",
    "tool_allowed_in_plan_mode",
]
