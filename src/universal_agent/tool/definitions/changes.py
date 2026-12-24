"""变更回滚工具。

`revert_change` 按 `change_id` 把文件恢复到某次 `write_file` / `edit_file` 之前的状态：
原来存在的文件写回备份字节，当初新建的文件删除。只做"撤销单次变更"这一件确定的事，
不做补丁库/审阅流（那属于后续批次）。

安全约束与写入工具同源：路径仍走 `execution.workspace` 的路径监狱；当前内容若已在
该次变更之后又被改过，默认拒绝覆盖（`FS_STALE_VERSION`），必须显式 `force=true`。
"""

from __future__ import annotations

import asyncio
import hashlib

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.definitions.edit_guard import ReadObservation
from universal_agent.tool.execution.changes import ChangeJournal
from universal_agent.tool.execution.local import LocalExecution
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome


class RevertChangeArgs(BaseModel):
    change_id: str = Field(description="变更编号（chg_ 开头），来自 write_file / edit_file 的返回")
    force: bool = Field(
        default=False,
        description="当前文件在该次变更后又被修改过时，是否仍然强制回滚（会覆盖后续修改）",
    )


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def build_change_tools(
    execution: LocalExecution,
    journal: ChangeJournal | None,
    *,
    observation: ReadObservation | None = None,
) -> list[ToolDefinition]:
    seen = observation if observation is not None else ReadObservation()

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
        # 原本存在的文件必须有写前备份才能恢复；新建文件的回滚是删除，不需要备份。
        if record.existed and not record.backup:
            return ToolOutcome(
                content=(
                    f"change {record.id} has no backup (file exceeded the snapshot limit); "
                    "cannot revert it automatically"
                ),
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        before = journal.backup_bytes(record) if record.existed else b""
        if record.existed and before is None:
            return ToolOutcome(
                content=f"backup for change {record.id} is missing or unreadable",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        target = execution.workspace.resolve(record.path)
        rel = execution.workspace.display(target)
        current_raw = await asyncio.to_thread(target.read_bytes) if target.is_file() else None
        current_sha = _sha256(current_raw) if current_raw is not None else None
        if current_sha != record.sha_after and not args.force:
            return ToolOutcome(
                content=(
                    f"{rel} was modified after change {record.id}; "
                    "set force=true to overwrite those changes"
                ),
                is_error=True,
                code=str(ErrorCode.FS_STALE_VERSION),
                value={"change_id": record.id, "path": rel},
            )
        if not record.existed:
            # 该变更是"新建文件"：回滚 = 删除它（并登记一条删除记录，使回滚本身也可撤回）。
            if target.is_file():
                if current_raw is not None:
                    journal.record(
                        path=rel,
                        existed=True,
                        before=current_raw,
                        sha_before=current_sha,
                        sha_after=None,
                        tool="revert_change",
                        session_id=ctx.session_id,
                        after_size=0,
                    )
                await asyncio.to_thread(target.unlink)
                seen.forget(ctx.session_id, rel)
                return ToolOutcome(
                    content=f"removed {rel} (change {record.id} reverted)",
                    value={
                        "change_id": record.id,
                        "path": rel,
                        "reverted": True,
                        "removed": True,
                    },
                )
            seen.forget(ctx.session_id, rel)
            return ToolOutcome(
                content=f"{rel} is already absent; change {record.id} needs no revert",
                value={"change_id": record.id, "path": rel, "reverted": True, "removed": False},
            )
        # 原本存在的文件：登记本次回滚（备份"回滚前"的内容），再把写前备份写回。
        assert before is not None
        journal.record(
            path=rel,
            existed=current_raw is not None,
            before=current_raw,
            sha_before=current_sha,
            sha_after=record.sha_before,
            tool="revert_change",
            session_id=ctx.session_id,
            after_size=len(before),
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(target.write_bytes, before)
        restored_sha = _sha256(before)
        seen.record(ctx.session_id, rel, restored_sha)
        return ToolOutcome(
            content=f"reverted change {record.id}: restored {rel}",
            value={"change_id": record.id, "path": rel, "reverted": True, "removed": False},
        )

    return [
        ToolDefinition(
            name="revert_change",
            priority=8,
            category="files",
            # 按需发现：模型只在需要撤销自己某次写入时才会想起它，不必常驻工具清单。
            always_visible=False,
            description=(
                "按 change_id 回滚一次 write_file / edit_file 的修改：原来存在的文件恢复为"
                "修改前内容，当初新建的文件会被删除。文件在变更后又被改过时需显式 force=true。"
            ),
            args_model=RevertChangeArgs,
            handler=revert_change,
            danger=DangerLevel.WRITE,
        )
    ]


__all__ = ["RevertChangeArgs", "build_change_tools"]
