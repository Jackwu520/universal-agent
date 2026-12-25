"""`task` 工具：把一段子任务交给独立的子代理，拿回它的结论。

为什么值得一个工具而不是"模型自己多调几次"：

- **上下文隔离**。一个"把 src 下所有模块的 import 关系梳理出来"的任务会读二十个文件，
  这些工具结果留在主对话里，就是二十条与主线无关的长文本——它们会一直占着预算，
  最后逼着压缩把真正重要的东西压掉。
- **可回看**。子代理有独立会话（`parent_session` 指向父会话），过程完整落盘。
  主对话只留一句结论，但"它到底怎么查的"随时能点进去看。
- **失败可归因**。子代理跑挂了不会污染父对话的历史，父只看到"未完成 + 原因"。

并行策略（受控，不是全局并发安全）：
- `readonly=true` 的子代理由装配层以 PermissionMode.READONLY 在**执行层**强制只读，
  注册表也裁到只读子集；它们可以在同一批次并行，并发数由 `subagent_max_parallel` 限制。
- `readonly=false`（写任务）保持串行：两个子代理同时改同一工作区会数据竞争，
  出问题后日志里看起来像"模型自己改错了文件"，几乎无法归因。
- 工具本身 `concurrency_safe=False`；并行资格由 `parallel_when`/`danger_when` 按参数细化，
  绝不把整个 task 标成并发安全。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from universal_agent.kernel.cancel import CancelToken
from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

# 回给父代理的文本上限。子代理的完整结论在它的会话里，主对话只需要结论，
# 不需要它走过的每一步——留太长会把父代理的上下文又撑起来，白做了隔离。
_REPLY_CLIP = 3_000


@dataclass(frozen=True, slots=True)
class SubagentRequest:
    prompt: str
    title: str
    parent_session: str
    turn: int
    # glob 列表，如 ("home_*",)。None = 继承父代理的全部工具。
    # 工具只负责原样传下去，裁剪发生在装配层——因为"哪些工具存在"只有那一层知道。
    capabilities: tuple[str, ...] | None = None
    # 当前统一任务里的计划步骤 id。装配层用它把子会话/子任务绑定到对应 DAG 节点，
    # 完成后把结论写回该节点（声明态，不冒充核验通过）。None = 普通独立委派。
    step_id: str | None = None
    # 只读子代理：装配层用 PermissionMode.READONLY 在**执行层**强制它只能调用 READ 工具，
    # 并把注册表裁到只读子集。即便 prompt 让它写，写工具也会被执行器拒绝（fail-closed）。
    # 只读子代理可并行（受全局并发上限约束）；写子代理一律串行。
    readonly: bool = False
    # 编排批次（P1-C2）的文件所有权：相对工作区的 posix glob 元组。非空=写型批次——
    # 装配层据此在该子会话的执行层强制隔离：只能写 owns 匹配的路径（write_file /
    # edit_file / propose_patch 由准入前路径校验把关），其余非 READ 工具（shell /
    # exec_argv / delete_path / apply_change / revert_change 等）一律拒绝。
    # 空元组=只读批次或普通委派，不登记所有权限制（行为与引入前完全一致）。
    owns: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SubagentResult:
    session_id: str
    text: str
    reason: str
    steps: int
    error: str | None = None


# `run` 由装配层实现（`product.runtime`），工具不关心子代理是怎么造出来的。
SubagentSpawner = Callable[[SubagentRequest, CancelToken | None], Awaitable[SubagentResult]]


@runtime_checkable
class SubagentRunRegistryLike(Protocol):
    """后台子代理登记处的最小接口（结构类型，避免 tools 层反向依赖 runtime 层）。"""

    def submit(
        self,
        *,
        parent_session: str,
        title: str,
        body: Callable[[CancelToken], Awaitable[tuple[str, str, str, int]]],
        parent_cancel: CancelToken | None = None,
        task_id: str | None = None,
    ) -> Any: ...

    def get(self, run_id: str) -> Any: ...

    def list_runs(self, *, parent_session: str | None = None) -> list[Any]: ...

    async def wait(self, run_ids: list[str], *, timeout_s: float | None = None) -> list[Any]: ...


class TaskArgs(BaseModel):
    description: str = Field(
        min_length=2,
        max_length=40,
        description="3–6 字任务标题，用作子会话名",
    )
    prompt: str = Field(
        min_length=1,
        description=(
            "自包含任务说明：子代理看不到当前对话，背景、目标、"
            "验收标准都要写进来；别写「参考上面」。"
        ),
    )
    capabilities: list[str] | None = Field(
        default=None,
        description=('只给子代理这些工具（glob，如 ["home_*"]）；不填继承当前工具集，不会更多。'),
    )
    readonly: bool = Field(
        default=False,
        description=(
            "true=只读（只能读/搜/查，执行层强制），适合调查梳理，可并行；"
            "false（默认）=可写，串行执行。"
        ),
    )
    step_id: str | None = Field(
        default=None,
        description=(
            "（可选）统一任务的计划步骤 id：DAG 节点委派时传，结论写回该节点；不传则是独立子会话。"
        ),
    )
    mode: Literal["blocking", "background"] = Field(
        default="blocking",
        description=(
            "blocking（默认，等子代理完成拿结论）或 background（立即返回 run_id，"
            "再用 task_status 查结果，wait=true 等待）；写入型（readonly=false）强制阻塞。"
        ),
    )


def _clip(text: str, limit: int = _REPLY_CLIP) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…（已截断，完整结论在上面的子会话里）"


def _render(result: SubagentResult) -> str:
    head = f"子代理{'完成' if result.reason == 'completed' else '未完成'}（会话 {result.session_id}，{result.steps} 步，reason={result.reason}）"
    if result.error:
        head += f"\n失败原因：{result.error}"
    body = _clip(result.text) if result.text.strip() else "（子代理没有输出文本结论）"
    return f"{head}\n\n{body}"


def _background_mode(args: TaskArgs) -> bool:
    """写入型子代理强制阻塞：并发写入会数据竞争，边界不随 mode 放开。"""
    return args.mode == "background" and args.readonly


def _task_status_value(task: object) -> str:
    status = getattr(task, "status", None)
    value = getattr(status, "value", status)
    return value if isinstance(value, str) else ""


def _task_primary_session(task: object) -> str | None:
    links = getattr(task, "links", None)
    session_id = getattr(links, "primary_session_id", None)
    return session_id if isinstance(session_id, str) else None


def _background_task_id(ctx: ToolContext) -> str | None:
    """后台子代理归属的统一任务 id；无法确认真实归属时返回 None。

    经既有服务袋取 `unified_task` 服务（duck typing，不 import task 域，避免分层倒挂）：
    - 缺失/异常/无当前任务 → None（保持无统一任务会话的后台提交兼容）；
    - 只绑定活动任务（ACTIVE）：PENDING/PAUSED/BLOCKED 均不绑定；
    - 同会话若存在多个活动任务（旧任务未终态、已被新任务替代）则无法确认唯一真实
      归属 → 保守返回 None，宁可不绑定也不误绑到旧/被替代任务。
    """
    service = ctx.services.get("unified_task")
    if service is None:
        return None
    try:
        current = service.current_for_session(ctx.session_id)  # type: ignore[attr-defined]
    except Exception:
        return None
    if current is None:
        return None
    task_id = getattr(current, "id", None)
    if not isinstance(task_id, str) or not task_id:
        return None
    if _task_status_value(current) != "active":
        return None
    bound_session = _task_primary_session(current)
    if bound_session is not None and bound_session != ctx.session_id:
        return None
    list_tasks = getattr(service, "list_tasks", None)
    if callable(list_tasks):
        try:
            active_ids = {
                str(getattr(task, "id", ""))
                for task in list(list_tasks())
                if _task_primary_session(task) == ctx.session_id
                and _task_status_value(task) == "active"
            }
        except Exception:
            return None
        if active_ids != {task_id}:
            return None
    return task_id


def build_task_tool() -> ToolDefinition:
    async def task(ctx: ToolContext, args: TaskArgs) -> ToolOutcome:
        spawner = ctx.services.get("subagent")
        if not callable(spawner):
            return ToolOutcome(
                content=(
                    "subagent is not available here: a subagent cannot spawn another subagent, "
                    "and headless runs may not provide the spawner"
                ),
                is_error=True,
                code=str(ErrorCode.TOOL_BLOCKED),
            )
        request = SubagentRequest(
            prompt=args.prompt,
            title=args.description,
            parent_session=ctx.session_id,
            turn=ctx.turn,
            capabilities=tuple(args.capabilities) if args.capabilities else None,
            readonly=args.readonly,
            step_id=args.step_id,
        )

        # 后台模式：提交后立即返回 run_id，主代理继续。复用 SubagentRunRegistry
        # （与 exec_jobs 同样的 asyncio.Task 登记模式），不新增调度器。
        if _background_mode(args):
            raw_registry = ctx.services.get("subagent_runs")
            if not isinstance(raw_registry, SubagentRunRegistryLike):
                return ToolOutcome(
                    content="后台子代理在当前运行中不可用（未装配运行登记处）。",
                    is_error=True,
                    code=str(ErrorCode.TOOL_BLOCKED),
                )

            async def run_body(token: CancelToken) -> tuple[str, str, str, int]:
                result = await spawner(request, token)
                return (
                    result.session_id,
                    result.text,
                    result.reason,
                    result.steps,
                )

            record = raw_registry.submit(
                parent_session=ctx.session_id,
                title=args.description,
                body=run_body,
                parent_cancel=ctx.cancel,
                task_id=_background_task_id(ctx),
            )
            return ToolOutcome(
                content=(
                    f"后台子代理已提交（run_id={record.run_id}），主任务可继续执行。"
                    f"之后用 task_status 查询（wait=true 等待并取回结果）。完整结论在子会话里。"
                ),
                is_error=False,
                value={
                    "run_id": record.run_id,
                    "mode": "background",
                    "readonly": args.readonly,
                    "state": record.state.value,
                    # 父子状态接续：提交回执只是"已在跑"，不是结论、更不是父级验收。
                    "verified": False,
                    "acceptance": "pending",
                },
            )

        result = await spawner(request, ctx.cancel)
        return ToolOutcome(
            content=_render(result),
            is_error=result.reason not in ("completed", "aborted"),
            code=None if result.reason in ("completed", "aborted") else str(ErrorCode.TOOL_FAILED),
            value={
                "session_id": result.session_id,
                "reason": result.reason,
                "steps": result.steps,
                "readonly": args.readonly,
                "mode": "blocking",
                # 父子状态接续：子代理结论只是"声明完成"（B-1 统一裁决 verified=False），
                # 与父级验收是两件事。显式回传这两个字段，避免上层把子任务成功
                # 误读成父级已核验通过；reason 保留子任务自身的执行状态。
                "verified": False,
                "acceptance": "declared",
            },
        )

    return ToolDefinition(
        name="task",
        # 前移到 shell 之前：让模型在"自己扫一堆文件"之前先看到委派选项。
        priority=8,
        category="delegation",
        # 按需发现：子代理委派是低频高级能力，tool_search 索引，模型判断需要时加载。
        always_visible=False,
        description=(
            "把可独立完成、会产生大量中间输出的子任务交给子代理，只拿回结论。"
            "【适合】跨文件/模块调查、独立资料分析——readonly=true，可并行、不碰工作区。"
            "【不适合】需与用户来回确认的事、一两次调用能做完的琐事——自己做。"
            "【用法】一条消息里发多个 readonly=true 的 task 即并行；改文件用 readonly=false，串行；"
            "子代理看不到当前对话，prompt 必须自包含；DAG 节点委派传 step_id，结论写回该节点（不等于核验通过）；"
            "继承当前权限档位。"
            "【后台】只读调查传 mode=background 立即拿 run_id，再用 task_status 取结果；写入型强制阻塞。"
        ),
        args_model=TaskArgs,
        handler=task,
        danger=DangerLevel.EXEC,
        # 整体仍非并发安全（写任务串行）——只在 readonly=true 时按参数放行并行。
        concurrency_safe=False,
        parallel_when=lambda arguments: arguments.get("readonly") is True,
        # 只读子代理的"派发"动作本身不写任何东西，按 READ 对待（ASK 模式自动放行、可并行）；
        # 子代理内部的任何写仍由它自己的执行器以 READONLY 档位拦截。
        danger_when=lambda arguments: (
            DangerLevel.READ if arguments.get("readonly") is True else DangerLevel.EXEC
        ),
        # 子代理要跑完自己的 turn（最多 max_steps 个 step），比普通工具长得多。
        timeout_s=1_800.0,
    )


class TaskStatusArgs(BaseModel):
    run_id: str = Field(default="", description="后台子代理 run_id；留空列出本会话全部")
    wait: bool = Field(
        default=False,
        description="true 时等待结束（有上限，不轮询），否则只查当前状态。",
    )
    timeout_s: float = Field(default=60.0, ge=1, le=600, description="wait 最长秒数")


def build_task_status_tool() -> ToolDefinition:
    """查询/等待后台子代理状态（TASK-02 结果回传）。无高频轮询：完成即由 Event 唤醒。"""

    async def task_status(ctx: ToolContext, args: TaskStatusArgs) -> ToolOutcome:
        raw_registry = ctx.services.get("subagent_runs")
        if not isinstance(raw_registry, SubagentRunRegistryLike):
            return ToolOutcome(
                content="后台子代理状态查询在当前运行中不可用。",
                is_error=True,
                code=str(ErrorCode.TOOL_BLOCKED),
            )
        if args.run_id:
            record = raw_registry.get(args.run_id)
            if record is None:
                return ToolOutcome(
                    content=f"未知 run_id={args.run_id}。",
                    is_error=True,
                    code=str(ErrorCode.TOOL_NOT_FOUND),
                )
            if args.wait and not record.state.terminal:
                records = await raw_registry.wait([args.run_id], timeout_s=args.timeout_s)
                record = records[0] if records else record
            view = record.public_view()
            return ToolOutcome(
                content=json.dumps(view, ensure_ascii=False),
                is_error=record.state.value in ("failed", "cancelled"),
                value=view,
            )
        # 列出本会话全部后台子代理
        records = raw_registry.list_runs(parent_session=ctx.session_id)
        views = [record.public_view() for record in records]
        return ToolOutcome(
            content=(json.dumps(views, ensure_ascii=False) if views else "本会话没有后台子代理。"),
            is_error=False,
            value={"runs": views},
        )

    return ToolDefinition(
        name="task_status",
        priority=6,
        category="delegation",
        always_visible=False,
        description=(
            "查询后台子代理状态：传 run_id 查单个（wait=true 等待并取回结果），"
            "不传列出本会话全部；完整结论在子会话里。"
        ),
        args_model=TaskStatusArgs,
        handler=task_status,
        danger=DangerLevel.READ,
        concurrency_safe=True,
        timeout_s=610.0,
    )


__all__ = [
    "SubagentRequest",
    "SubagentResult",
    "SubagentSpawner",
    "TaskArgs",
    "TaskStatusArgs",
    "build_task_status_tool",
    "build_task_tool",
]
