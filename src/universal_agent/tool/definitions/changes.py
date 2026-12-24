"""变更审阅工具：propose_patch / apply_change / revert_change。

- `propose_patch` 只把"提议后的字节"存进工作区之外的变更台账（status=pending），
  **不写工作区**，供用户/前端审阅 diff 后再决定应用还是丢弃。
- `apply_change` 把待审阅提议落盘：落盘前校验目标文件当前 sha256 仍等于提议时的
  `sha_before`，被外部改过就拒绝（`FS_STALE_VERSION`）；成功后记录置为 applied。
- `revert_change` 按 `change_id` 撤销：pending 记录被丢弃（不改盘）；applied 记录
  恢复为写前内容、新建文件删除；已在变更后又被改过时默认拒绝，需显式 `force=true`。

安全约束与写入工具同源：路径仍走 `execution.workspace` 的路径监狱；`change_id`
必须匹配 `chg_<12 hex>`（台账层校验，绝不拿参数拼路径）；真实写盘与状态流转逻辑
都在 `execution.changes` 的 `apply_pending` / `revert_record` 里，工具与 REST 共用一套。
"""

from __future__ import annotations

import asyncio
import hashlib

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.definitions.edit_guard import ReadObservation
from universal_agent.tool.execution.changes import (
    ChangeError,
    ChangeJournal,
    apply_pending,
    revert_record,
    unified_diff_text,
)
from universal_agent.tool.execution.local import ExecError, LocalExecution
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome


class ProposePatchArgs(BaseModel):
    path: str = Field(description="要修改的文件路径")
    old_string: str = Field(
        min_length=1, description="被替换的原文，必须唯一匹配（除非 replace_all）"
    )
    new_string: str = Field(description="替换后的文本")
    replace_all: bool = Field(default=False, description="是否替换所有匹配")


class ApplyChangeArgs(BaseModel):
    change_id: str = Field(description="待审阅的变更编号（chg_ 开头），来自 propose_patch 的返回")


class RevertChangeArgs(BaseModel):
    change_id: str = Field(description="变更编号（chg_ 开头），来自 write_file / edit_file 的返回")
    force: bool = Field(
        default=False,
        description="当前文件在该次变更后又被修改过时，是否仍然强制回滚（会覆盖后续修改）",
    )


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _error_outcome(exc: ChangeError) -> ToolOutcome:
    return ToolOutcome(
        content=exc.message,
        is_error=True,
        code=exc.code,
        value=exc.value,
    )


def _revert_content(result: dict[str, JsonValue]) -> str:
    change_id = result.get("change_id")
    path = result.get("path")
    action = result.get("action")
    if action == "discarded":
        return f"discarded pending change {change_id}: {path}"
    if action == "removed":
        return f"removed {path} (change {change_id} reverted)"
    if action == "already_absent":
        return f"{path} is already absent; change {change_id} needs no revert"
    return f"reverted change {change_id}: restored {path}"


def build_change_tools(
    execution: LocalExecution,
    journal: ChangeJournal | None,
    *,
    observation: ReadObservation | None = None,
) -> list[ToolDefinition]:
    seen = observation if observation is not None else ReadObservation()

    async def propose_patch(ctx: ToolContext, args: ProposePatchArgs) -> ToolOutcome:
        if journal is None:
            return ToolOutcome(
                content="change journal is not configured; propose_patch is unavailable",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        target = execution.workspace.resolve(args.path)
        if not target.exists():
            # 与 edit_file 同源：缺失/目录由 LocalExecution.read_text 抛同样的 ExecError。
            raise ExecError(f"file not found: {args.path}", details={"path": args.path})
        if target.is_dir():
            raise ExecError(f"is a directory: {args.path}", details={"path": args.path})
        raw = await asyncio.to_thread(target.read_bytes)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return ToolOutcome(
                content=f"{args.path} is not valid UTF-8 text; cannot propose a patch for it",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
                value={"path": args.path},
            )
        count = text.count(args.old_string)
        if count == 0:
            return ToolOutcome(
                content=f"old_string not found in {args.path}",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        if count > 1 and not args.replace_all:
            return ToolOutcome(
                content=(
                    f"old_string matches {count} times in {args.path}; "
                    "add more context or set replace_all=true"
                ),
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        rel = execution.workspace.display(target)
        sha_before = _sha256(raw)
        updated = text.replace(args.old_string, args.new_string, -1 if args.replace_all else 1)
        updated_bytes = updated.encode("utf-8")
        sha_after = _sha256(updated_bytes)
        # 只写台账（工作区之外），不写目标文件；审阅通过后由 apply_change 落盘。
        record = journal.record_pending(
            path=rel,
            existed=True,
            before=raw,
            after=updated_bytes,
            sha_before=sha_before,
            sha_after=sha_after,
            tool="propose_patch",
            session_id=ctx.session_id,
        )
        diff, diff_truncated = unified_diff_text(text, updated, path=rel)
        replaced = count if args.replace_all else 1
        return ToolOutcome(
            content=f"proposed patch for {args.path} (change {record.id}) (pending)",
            value={
                "change_id": record.id,
                "path": rel,
                "status": "pending",
                "replacements": replaced,
                "diff": diff,
                "diff_truncated": diff_truncated,
            },
        )

    async def apply_change(ctx: ToolContext, args: ApplyChangeArgs) -> ToolOutcome:
        if journal is None:
            return ToolOutcome(
                content="change journal is not configured; apply_change is unavailable",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        record = journal.get(args.change_id)
        if record is None:
            return ToolOutcome(
                content=f"change not found: {args.change_id}",
                is_error=True,
                code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
            )
        try:
            result = await apply_pending(
                execution.workspace, journal, record, session_id=ctx.session_id
            )
        except ChangeError as exc:
            return _error_outcome(exc)
        rel = result.get("path")
        sha_after = result.get("sha_after")
        if isinstance(rel, str) and isinstance(sha_after, str):
            # 应用后文件已是最新内容：登记观察指纹，后续 edit_file 不必重新读。
            seen.record(ctx.session_id, rel, sha_after)
        return ToolOutcome(
            content=f"applied change {result.get('change_id')}: wrote {rel}",
            value=result,
        )

    async def revert_change(ctx: ToolContext, args: RevertChangeArgs) -> ToolOutcome:
        if journal is None:
            return ToolOutcome(
                content="change journal is not configured; revert_change is unavailable",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        record = journal.get(args.change_id)
        if record is None:
            return ToolOutcome(
                content=f"change not found: {args.change_id}",
                is_error=True,
                code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
            )
        try:
            result = await revert_record(
                execution.workspace,
                journal,
                record,
                session_id=ctx.session_id,
                force=args.force,
                observation=seen,
            )
        except ChangeError as exc:
            return _error_outcome(exc)
        return ToolOutcome(content=_revert_content(result), value=result)

    return [
        ToolDefinition(
            name="propose_patch",
            priority=8,
            category="files",
            # 按需发现：模型有直接写盘工具，只有在需要"先给用户审阅再应用"时才走它。
            always_visible=False,
            description=(
                "提出对已有文件的修改提议：只暂存到变更台账，不写入文件。old_string 必须"
                "唯一匹配（除非 replace_all）。审阅后用 apply_change 应用，或用 revert_change 丢弃。"
            ),
            args_model=ProposePatchArgs,
            handler=propose_patch,
            danger=DangerLevel.WRITE,
            target_args=("path",),
        ),
        ToolDefinition(
            name="apply_change",
            priority=8,
            category="files",
            always_visible=False,
            description=(
                "应用 propose_patch 产生的待审阅提议（按 change_id）：落盘前校验文件自提议后"
                "未被改动，否则拒绝并报 FS_STALE_VERSION。"
            ),
            args_model=ApplyChangeArgs,
            handler=apply_change,
            danger=DangerLevel.WRITE,
        ),
        ToolDefinition(
            name="revert_change",
            priority=8,
            category="files",
            # 按需发现：模型只在需要撤销自己某次写入时才会想起它，不必常驻工具清单。
            always_visible=False,
            description=(
                "按 change_id 撤销一次变更：待审阅提议被丢弃（不写盘）；已应用的 write_file / "
                "edit_file / apply_change 恢复为修改前内容，当初新建的文件会被删除。文件在变更后"
                "又被改过时需显式 force=true。"
            ),
            args_model=RevertChangeArgs,
            handler=revert_change,
            danger=DangerLevel.WRITE,
        ),
    ]


__all__ = [
    "ApplyChangeArgs",
    "ProposePatchArgs",
    "RevertChangeArgs",
    "build_change_tools",
]
