"""任务工作记忆工具：`task_recall`（只读回查）与 `task_note`（模型笔记）。

两者都通过 `ToolContext.services` 调用会话层能力，工具模块本身不 import
`agent/context`（分层约束：capabilities rank 4 不能依赖 context rank 5）。
服务未装配（关闭开关、直接调用工具上下文）时返回明确的 TOOL_BLOCKED 说明，
而不是装作成功或静默空结果。

- `task_recall`：按记录号、自然关键词、类别回查当前任务/显式共享记录，支持有界
  分页；默认只返回当前生效记录，明确要求回顾历史时才标注返回废弃/替代版本。
- `task_note`：主模型补充技术事实、决策理由、失败记录、待确认项；不能改写用户
  原文、正式 Goal 或程序核验记录（由服务层权威规则拒绝）。
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, Field

from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.security.policy.permission import DangerLevel


class TaskRecallArgs(BaseModel):
    query: str = Field(
        default="", description="自然语言关键词、代码符号、文件路径、错误码或记录号（如 R12）。"
    )
    record_id: str | None = Field(default=None, description="精确按记录号回查，如 R12。")
    kinds: list[str] | None = Field(
        default=None,
        description="限定记录类别：goal/constraint/decision/fact/evidence/failure/open_question/progress/artifact/note。",
    )
    include_history: bool = Field(
        default=False,
        description="是否包含被替代/撤销的历史版本（仅回顾历史时用；返回会逐条标注历史状态）。",
    )
    limit: int = Field(default=5, ge=1, le=20, description="本页最多返回条数。")
    offset: int = Field(default=0, ge=0, description="分页偏移；用上次结果给出的 next_offset。")
    task: str | None = Field(
        default=None, description="查看其他任务的共享记录时指定任务标识；默认当前任务。"
    )


class TaskNoteArgs(BaseModel):
    action: Literal["put", "supersede", "conflict", "retire", "share"] = Field(
        default="put",
        description="put 新记录；supersede 替代自己之前的笔记；conflict 标注与现有记录的分歧；retire 撤销自己的笔记；share 标记可复用事实。",
    )
    kind: str = Field(
        default="fact",
        description="事实类别：fact/decision/failure/open_question/progress/note/artifact。不能写 constraint/goal/evidence 类权威记录。",
    )
    text: str = Field(default="", description="记录正文（简短、可核实；不要粘贴大段原文）。")
    record_id: str | None = Field(default=None, description="retire/share 的目标记录号，如 R12。")
    supersedes: list[str] = Field(
        default_factory=list, description="被替代的旧记录号（只能是模型自己写的笔记）。"
    )
    depends_on: list[str] = Field(default_factory=list, description="依赖的记录号。")
    conflicts_with: list[str] = Field(
        default_factory=list, description="与之存在分歧的记录号（两条都保留，由用户裁决）。"
    )
    evidence: list[str] = Field(
        default_factory=list,
        description="证据引用：seq:<事件编号> / path:<工作区相对路径> / R<记录号>；必须真实存在。",
    )


async def _call_service(fn: Any, **kwargs: Any) -> Any:
    result = fn(**kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


async def _task_recall(ctx: ToolContext, args: TaskRecallArgs) -> ToolOutcome:
    services = getattr(ctx, "services", None)
    recall = services.get("task_recall") if isinstance(services, Mapping) else None
    if not callable(recall):
        return ToolOutcome(
            content="任务回查在当前运行中不可用（未启用开关或未装配会话服务）。请改用现有文件/会话工具或直接询问用户。",
            is_error=True,
            code=ErrorCode.TOOL_BLOCKED,
        )
    try:
        result = await _call_service(
            recall,
            query=args.query,
            record_id=args.record_id,
            kinds=args.kinds,
            include_history=args.include_history,
            limit=args.limit,
            offset=args.offset,
            task=args.task,
        )
    except ValueError as exc:
        return ToolOutcome(
            content=f"任务回查参数不合法：{exc}",
            is_error=True,
            code=ErrorCode.TOOL_INVALID_ARGUMENTS,
        )
    except Exception as exc:  # pragma: no cover - 防御性兜底
        return ToolOutcome(
            content=f"任务回查失败：{exc}",
            is_error=True,
            code=ErrorCode.TOOL_FAILED,
        )
    if not isinstance(result, Mapping):
        return ToolOutcome(
            content="任务回查返回了无法识别的结果。",
            is_error=True,
            code=ErrorCode.TOOL_FAILED,
        )
    return ToolOutcome(
        content=str(result.get("content", "")),
        is_error=bool(result.get("is_error", False)),
        code=result.get("code"),
        value=result.get("value"),
    )


async def _task_note(ctx: ToolContext, args: TaskNoteArgs) -> ToolOutcome:
    services = getattr(ctx, "services", None)
    service = services.get("task_memory") if isinstance(services, Mapping) else None
    note = getattr(service, "note", None)
    if not callable(note):
        return ToolOutcome(
            content="任务笔记在当前运行中不可用（未启用开关或未装配会话服务）。",
            is_error=True,
            code=ErrorCode.TOOL_BLOCKED,
        )
    try:
        record = note(
            action=args.action,
            kind=args.kind,
            text=args.text,
            record_id=args.record_id,
            supersedes=list(args.supersedes),
            depends_on=list(args.depends_on),
            conflicts_with=list(args.conflicts_with),
            evidence=list(args.evidence),
            turn=ctx.turn,
            step=ctx.step,
        )
    except ValueError as exc:
        return ToolOutcome(
            content=f"任务笔记未写入：{exc}",
            is_error=True,
            code=ErrorCode.TOOL_INVALID_ARGUMENTS,
        )
    record_id = getattr(record, "id", None)
    status = getattr(record, "status", None)
    text = getattr(record, "text", "")
    if args.action == "retire":
        content = f"已撤销记录 {record_id}（历史版本仍可回查，不再作为当前事实注入）。"
    elif args.action == "share":
        content = f"已把记录 {record_id} 标记为可共享事实（仅在用户明确允许时使用）。"
    else:
        content = f"已登记任务记录 {record_id}（{args.kind}/{status}）：{text[:120]}"
    return ToolOutcome(
        content=content,
        value={"record_id": record_id, "status": status, "kind": args.kind},
    )


def build_task_recall_tool() -> ToolDefinition:
    return ToolDefinition(
        name="task_recall",
        priority=12,
        category="task_memory",
        always_visible=True,
        description=(
            "只读回查当前任务的工作记忆（目标、约束、决策、失败记录、证据与产物引用），"
            "支持记录号、自然语言关键词、文件路径与错误码；有界分页。"
            "当前生效记录优先，被替代/撤销的历史版本会标注；证据只返回出处定位，"
            "读取文件内容仍用现有文件工具并遵守同样的权限与工作区限制。"
        ),
        args_model=TaskRecallArgs,
        handler=_task_recall,
        danger=DangerLevel.READ,
        concurrency_safe=True,
        timeout_s=10.0,
    )


def build_task_note_tool() -> ToolDefinition:
    return ToolDefinition(
        name="task_note",
        priority=13,
        category="task_memory",
        # 按需发现：写笔记是低频能力，回查(task_recall)常驻、写入按需。
        always_visible=False,
        description=(
            "登记一条带来源的任务笔记（技术事实、决策理由、失败记录、待确认项）。"
            "只能补充陈述，不能改写用户原文、正式 Goal、验收条件或程序核验结果；"
            "替代旧笔记用 action=supersede，存在分歧用 action=conflict 保留双方并标注。"
        ),
        args_model=TaskNoteArgs,
        handler=_task_note,
        danger=DangerLevel.READ,
        concurrency_safe=False,
        timeout_s=10.0,
    )


def build_task_memory_tools() -> list[ToolDefinition]:
    return [build_task_recall_tool(), build_task_note_tool()]


__all__ = [
    "TaskNoteArgs",
    "TaskRecallArgs",
    "build_task_memory_tools",
    "build_task_note_tool",
    "build_task_recall_tool",
]
