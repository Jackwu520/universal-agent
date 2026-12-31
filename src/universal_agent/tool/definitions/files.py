"""文件类内置工具。

共同约束：所有路径都过 `LocalExecution`（内含工作区监狱），工具本身不拼绝对路径。
`read_file` 返回带行号的内容——模型要能精确引用行，否则 `edit_file` 只能靠模糊匹配猜。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import BaseModel, Field

from universal_agent.kernel.errors import ErrorCode
from universal_agent.kernel.fs import CommitChecks, FileChangedDuringWrite
from universal_agent.model.types import JsonValue
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.definitions.edit_guard import ReadObservation, check_observed
from universal_agent.tool.execution.changes import (
    APPLIED,
    FAILED,
    ChangeError,
    ChangeJournal,
    plan_text_replacement,
    sha256_hex,
    unified_diff_text,
)
from universal_agent.tool.execution.local import (
    SKIP_DIR_NAMES,
    ExecError,
    LocalExecution,
    UneditableTextError,
)
from universal_agent.tool.types import (
    ResultPolicy,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)

MAX_READ_LINES = 2000
# edit_file 的整文件读取上限：编辑要写回整份文本，超过上限必须拒绝而不是
# 把截断后的中间省略内容写回磁盘（07-01，D5 复用 TOOL_FAILED 明确告知原因）。
MAX_EDIT_BYTES = 4_000_000
# grep 扫描跳过目录集合 `SKIP_DIR_NAMES` 定义在 `tool/execution/local.py`，
# 与 `delete_path` 的目录影响面枚举共用同一份口径。


class ReadFileArgs(BaseModel):
    path: str = Field(description="相对工作区根目录的文件路径")
    offset: int = Field(default=1, ge=1, description="起始行号（1 基），续读用")
    limit: int = Field(
        default=600,
        ge=1,
        le=MAX_READ_LINES,
        description=f"最多读取行数（1~{MAX_READ_LINES}）",
    )


class WriteFileArgs(BaseModel):
    path: str = Field(description="相对工作区根目录的文件路径")
    content: str = Field(description="完整文件内容（会覆盖原文件）")


class EditFileArgs(BaseModel):
    path: str = Field(description="要修改的文件路径")
    old_string: str = Field(
        min_length=1, description="被替换的原文，必须唯一匹配（除非 replace_all）"
    )
    new_string: str = Field(description="替换后的文本")
    replace_all: bool = Field(default=False, description="是否替换所有匹配")


class ListDirArgs(BaseModel):
    path: str = Field(default=".", description="目录路径")


class GlobArgs(BaseModel):
    pattern: str = Field(description="glob 模式，如 **/*.py")
    limit: int = Field(default=200, ge=1, le=2000)
    group_by_dir: bool = Field(
        default=False,
        description=(
            "按直接父目录分组计数，返回每个目录的匹配数而不是逐个列路径。"
            "适合回答「每个目录有多少个 .py」这类统计，避免退回 shell 用 find|wc。"
            "分组模式统计全部匹配，limit 只限制输出的目录条数。"
        ),
    )


class GrepArgs(BaseModel):
    pattern: str = Field(description="Python 正则表达式")
    include: str | None = Field(default=None, description="只搜索匹配该 glob 的文件，如 *.py")
    max_results: int = Field(default=80, ge=1, le=500)


def _numbered(text: str, start: int) -> str:
    lines = text.splitlines()
    width = len(str(start + len(lines)))
    return "\n".join(f"{start + i:>{width}}| {line}" for i, line in enumerate(lines))


def build_file_tools(
    execution: LocalExecution,
    *,
    observation: ReadObservation | None = None,
    changes: ChangeJournal | None = None,
) -> list[ToolDefinition]:
    """文件工具。

    `observation` 是编辑前观察守卫（read-before-edit）的共享记录：不传就现造一个，
    于是只调 `build_file_tools(execution)` 的调用点无需改动；`build_default_tools`
    会把同一个实例同时交给 `revert_change`，让回滚后的版本状态也保持一致。
    `changes` 是变更台账：不传则不记录写前备份（回滚工具不可用），产品层始终注入。
    """
    seen = observation if observation is not None else ReadObservation()

    def scheduled_write(ctx: ToolContext) -> bool:
        # 两个标记都不存在才是普通写入；残缺装配不能降级成无守卫写入。
        return "scheduled_prompt" in ctx.services or "scheduled_commit" in ctx.services

    def write_checks(ctx: ToolContext, tool: str, path: str, target: Path) -> CommitChecks:
        if not scheduled_write(ctx):
            return {}
        guard = ctx.services.get("scheduled_commit")
        if ctx.services.get("scheduled_prompt") is not True or not callable(guard):
            raise PermissionError("定时写入缺少提交守卫")

        def verify_path() -> None:
            try:
                if execution.workspace.resolve(path) != target:
                    raise PermissionError("定时写入目标已改变")
            except (ExecError, RuntimeError, ValueError) as exc:
                raise PermissionError("无法确认定时写入目标") from exc

        @contextmanager
        def before_replace(actual: Path) -> Iterator[None]:
            if actual != target:
                raise PermissionError("定时写入与原目标不符")
            with guard(ctx, tool, path, verify_path):
                yield

        verify_path()
        return {"replace_guard": before_replace}

    async def read_file(ctx: ToolContext, args: ReadFileArgs) -> ToolOutcome:
        # 展示文本与登记指纹来自同一次读盘：两次读之间若有外部保存，模型会看到旧内容
        # 却拿到新版本指纹，之后基于旧内容的覆盖就绕过了 read-before-edit 守卫。
        text, truncated, sha = await execution.read_text_with_sha(args.path, limit=400_000)
        lines = text.splitlines()
        window = lines[args.offset - 1 : args.offset - 1 + args.limit]
        if not window:
            return ToolOutcome(
                content=f"{args.path} has {len(lines)} lines; offset {args.offset} is past the end",
                is_error=True,
                code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
            )
        # 成功读到内容后登记观察指纹：之后覆盖/编辑这个文件时，守卫据此判断
        # "本会话、本工作区读过"且"读后未变"。指纹不受分页/解码影响。
        target = execution.workspace.resolve(args.path)
        seen.record(
            ctx.session_id,
            execution.workspace.display(target),
            sha,
            workspace_root=str(execution.workspace.root),
        )
        body = _numbered("\n".join(window), args.offset)
        notes: list[str] = []
        if truncated:
            notes.append("文件过大，读取内容已截断")
        if args.offset - 1 + len(window) < len(lines):
            notes.append(f"仅显示 {len(window)}/{len(lines)} 行，可用 offset 继续读")
        suffix = "\n\n[" + "；".join(notes) + "]" if notes else ""
        return ToolOutcome(content=body + suffix, value={"lines": len(lines)})

    async def write_file(ctx: ToolContext, args: WriteFileArgs) -> ToolOutcome:
        target = execution.workspace.resolve(args.path)
        rel = execution.workspace.display(target)
        existed = target.is_file()
        before_raw: bytes | None = None
        before_text: str | None = None
        sha_before: str | None = None
        if existed:
            before_raw = await asyncio.to_thread(target.read_bytes)
            sha_before = sha256_hex(before_raw)
            # 覆盖已有文件必须先读过且读后未变；新建文件不拦。
            guard = check_observed(
                seen,
                session_id=ctx.session_id,
                path=rel,
                current_sha256=sha_before,
                workspace_root=str(execution.workspace.root),
            )
            if guard is not None:
                return guard
            before_text = before_raw.decode("utf-8", errors="replace")
        after_raw = args.content.encode("utf-8")
        sha_after = sha256_hex(after_raw)
        can_record = changes is not None and not (target.exists() and not target.is_file())
        intent = None
        if can_record:
            assert changes is not None
            # 先原子落盘写前备份与待确认记录，再替换目标；备份失败则绝不触碰目标文件。
            try:
                intent = changes.record_intent(
                    path=rel,
                    existed=existed,
                    before=before_raw,
                    sha_before=sha_before,
                    sha_after=sha_after,
                    tool="write_file",
                    session_id=ctx.session_id,
                    after_size=len(after_raw),
                )
            except (OSError, ChangeError) as exc:
                return ToolOutcome(
                    content=(
                        f"failed to prepare backup for {rel}: {exc}; original file left unchanged"
                    ),
                    is_error=True,
                    code=str(ErrorCode.TOOL_FAILED),
                    value={"path": rel},
                )
        try:
            # 提交替换前复核目标仍等于刚读到的版本（新建文件则要求仍不存在），关闭
            # "读取/观察判断 → 实际替换"之间的并发修改窗口（R2）。
            size = await execution.write_text(
                args.path,
                args.content,
                expected_sha256=sha_before,
                expect_absent=not existed,
                **write_checks(ctx, "write_file", args.path, target),
            )
        except FileChangedDuringWrite as exc:
            if intent is not None:
                assert changes is not None
                changes.set_status(intent.id, FAILED)
            return ToolOutcome(
                content=(
                    f"{rel} changed after it was inspected ({exc}); refusing to overwrite it; "
                    "re-read the file and try again"
                ),
                is_error=True,
                code=str(ErrorCode.FS_STALE_VERSION),
                value={"path": rel},
            )
        except OSError as exc:
            if intent is not None:
                assert changes is not None
                changes.set_status(intent.id, FAILED)
            # 原子写失败已保证原文件完整；intent 已标记 failed，不产生可撤销的虚假变更。
            return ToolOutcome(
                content=f"failed to write {rel}: {exc}; original file left unchanged",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
                value={"path": rel},
            )
        seen.record(ctx.session_id, rel, sha_after, workspace_root=str(execution.workspace.root))
        record_id: str | None = None
        if intent is not None:
            assert changes is not None
            changes.set_status(intent.id, APPLIED)
            record_id = intent.id
        diff, diff_truncated = unified_diff_text(before_text, args.content, path=rel)
        value: dict[str, JsonValue] = {
            "bytes": size,
            "created": not existed,
            "diff": diff,
            "diff_truncated": diff_truncated,
        }
        content = f"wrote {size} bytes to {args.path}"
        if record_id is not None:
            value["change_id"] = record_id
            content = f"{content} (change {record_id})"
        return ToolOutcome(content=content, value=value)

    async def edit_file(ctx: ToolContext, args: EditFileArgs) -> ToolOutcome:
        original = execution.workspace.resolve(args.path) if scheduled_write(ctx) else None
        try:
            text, before_raw = await execution.read_text_for_edit(args.path, limit=MAX_EDIT_BYTES)
        except UneditableTextError as exc:
            return ToolOutcome(
                content=exc.message,
                is_error=True,
                code=str(exc.code),
                value={"path": args.path},
            )
        # 唯一匹配检查放在守卫之前：它不改文件，先把"匹配到几处"这个更具体的诊断
        # 告诉模型；守卫只负责拦截"没读过 / 读后文件变了"。既有调用语义保持不变。
        plan = plan_text_replacement(
            text,
            old_string=args.old_string,
            new_string=args.new_string,
            replace_all=args.replace_all,
            path=args.path,
        )
        if isinstance(plan, str):
            return ToolOutcome(
                content=plan,
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
            )
        target = original or execution.workspace.resolve(args.path)
        rel = execution.workspace.display(target)
        sha_before = sha256_hex(before_raw)
        guard = check_observed(
            seen,
            session_id=ctx.session_id,
            path=rel,
            current_sha256=sha_before,
            workspace_root=str(execution.workspace.root),
        )
        if guard is not None:
            return guard
        updated, updated_bytes, replaced = plan
        sha_after = sha256_hex(updated_bytes)
        intent = None
        if changes is not None:
            # 先落写前备份与待确认记录，再替换目标；备份失败则绝不触碰目标文件。
            try:
                intent = changes.record_intent(
                    path=rel,
                    existed=True,
                    before=before_raw,
                    sha_before=sha_before,
                    sha_after=sha_after,
                    tool="edit_file",
                    session_id=ctx.session_id,
                    after_size=len(updated_bytes),
                )
            except (OSError, ChangeError) as exc:
                return ToolOutcome(
                    content=(
                        f"failed to prepare backup for {rel}: {exc}; original file left unchanged"
                    ),
                    is_error=True,
                    code=str(ErrorCode.TOOL_FAILED),
                    value={"path": rel},
                )
        try:
            # 提交替换前复核目标仍等于编辑读取时的版本，关闭并发修改窗口（R2）。
            await execution.write_text(
                args.path,
                updated,
                expected_sha256=sha_before,
                **write_checks(ctx, "edit_file", args.path, target),
            )
        except FileChangedDuringWrite as exc:
            if intent is not None:
                assert changes is not None
                changes.set_status(intent.id, FAILED)
            return ToolOutcome(
                content=(
                    f"{rel} changed after it was read ({exc}); refusing to overwrite it; "
                    "re-read the file and try again"
                ),
                is_error=True,
                code=str(ErrorCode.FS_STALE_VERSION),
                value={"path": rel},
            )
        except OSError as exc:
            if intent is not None:
                assert changes is not None
                changes.set_status(intent.id, FAILED)
            # 原子写失败已保证原文件完整；intent 已标记 failed。
            return ToolOutcome(
                content=f"failed to write {rel}: {exc}; original file left unchanged",
                is_error=True,
                code=str(ErrorCode.TOOL_FAILED),
                value={"path": rel},
            )
        seen.record(ctx.session_id, rel, sha_after, workspace_root=str(execution.workspace.root))
        record_id = None
        if intent is not None:
            assert changes is not None
            changes.set_status(intent.id, APPLIED)
            record_id = intent.id
        diff, diff_truncated = unified_diff_text(text, updated, path=rel)
        value: dict[str, JsonValue] = {
            "replacements": replaced,
            "diff": diff,
            "diff_truncated": diff_truncated,
        }
        content = f"replaced {replaced} occurrence(s)"
        if record_id is not None:
            value["change_id"] = record_id
            content = f"{content} (change {record_id})"
        return ToolOutcome(content=content, value=value)

    async def list_dir(ctx: ToolContext, args: ListDirArgs) -> ToolOutcome:
        entries = await execution.list_dir(args.path)
        return ToolOutcome(content="\n".join(entries) or "(empty)", value={"count": len(entries)})

    async def glob_files(ctx: ToolContext, args: GlobArgs) -> ToolOutcome:
        if args.group_by_dir:
            counts = await execution.glob_grouped(args.pattern)
            ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
            lines = [f"{directory}: {count}" for directory, count in ordered[: args.limit]]
            lines.append(f"合计 {sum(counts.values())} 个匹配，分布在 {len(counts)} 个目录")
            # JsonValue 的 dict 分支是不变的：`dict[str, int]` 放不进去，逐项写一遍。
            groups: dict[str, JsonValue] = {}
            for directory, count in counts.items():
                groups[directory] = count
            return ToolOutcome(
                content="\n".join(lines),
                value={"count": sum(counts.values()), "groups": groups},
            )
        matches = await execution.glob(args.pattern, limit=args.limit)
        return ToolOutcome(
            content="\n".join(matches) or "(no match)", value={"count": len(matches)}
        )

    async def grep(ctx: ToolContext, args: GrepArgs) -> ToolOutcome:
        try:
            regex = re.compile(args.pattern)
        except re.error as exc:
            return ToolOutcome(
                content=f"invalid regex: {exc}",
                is_error=True,
                code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
            )
        hits = await asyncio.to_thread(_grep_sync, execution, regex, args.include, args.max_results)
        return ToolOutcome(content="\n".join(hits) or "(no match)", value={"count": len(hits)})

    return [
        ToolDefinition(
            name="read_file",
            priority=0,
            category="files",
            always_visible=True,
            description=(
                "读取工作区内文件（带行号）。大文件用 offset/limit 分页"
                f"（单次最多 {MAX_READ_LINES} 行），截断会标注，按 offset 续读。"
            ),
            args_model=ReadFileArgs,
            handler=read_file,
            danger=DangerLevel.READ,
            concurrency_safe=True,
            # 它已经有 offset/limit：旧 spill 路径不再重复落盘，避免"读 spill 文件又落盘"死循环。
            # 第一层治理仍会按 FILE 策略把超长结果有界化，原文位置永不丢失。
            spillable=False,
            result_policy=ResultPolicy.FILE,
        ),
        ToolDefinition(
            name="write_file",
            priority=1,
            category="files",
            always_visible=True,
            description="写入（覆盖）工作区内文件，父目录会自动创建。",
            args_model=WriteFileArgs,
            handler=write_file,
            danger=DangerLevel.WRITE,
            # CLOSE-01：声明资源目标参数键，执行证据据此严格绑定写入目标。
            target_args=("path",),
            # 只写自己声明的路径；同一批并发写由上层计划的 resource 冲突键保守串行。
            concurrency_safe=True,
        ),
        ToolDefinition(
            name="edit_file",
            priority=2,
            category="files",
            always_visible=True,
            description="按原文精确替换文件片段。old_string 必须唯一匹配，除非 replace_all。",
            args_model=EditFileArgs,
            handler=edit_file,
            danger=DangerLevel.WRITE,
            target_args=("path",),
        ),
        ToolDefinition(
            name="list_dir",
            priority=3,
            category="files",
            always_visible=True,
            description="列出目录条目（目录以 / 结尾）。",
            args_model=ListDirArgs,
            handler=list_dir,
            danger=DangerLevel.READ,
            concurrency_safe=True,
        ),
        ToolDefinition(
            name="glob",
            priority=6,
            category="search_files",
            # 按需发现：搜索类工具由 tool_search 索引，模型需要时 tool_load 加载。
            # 常驻集只留 read_file/list_dir/shell 等环境感知的最小集（方案 C 激进瘦身）。
            always_visible=False,
            description=(
                "按 glob 模式查找文件，如 **/*.py。"
                "设 group_by_dir=true 可按父目录统计数量（回答「每个目录几个 py」），"
                "不必退回 shell 拼 find|wc。"
            ),
            args_model=GlobArgs,
            handler=glob_files,
            danger=DangerLevel.READ,
            concurrency_safe=True,
        ),
        ToolDefinition(
            name="grep",
            priority=7,
            category="search_files",
            # 按需发现：同 glob，避免简单问答也背上搜索工具 schema。
            always_visible=False,
            description="在工作区内按正则搜索文本，返回 路径:行号: 内容。",
            args_model=GrepArgs,
            handler=grep,
            danger=DangerLevel.READ,
            concurrency_safe=True,
        ),
    ]


def _grep_sync(
    execution: LocalExecution, regex: re.Pattern[str], include: str | None, max_results: int
) -> list[str]:
    root = execution.workspace.root
    hits: list[str] = []
    for path in root.rglob(include or "*"):
        if len(hits) >= max_results:
            break
        if not path.is_file():
            continue
        if SKIP_DIR_NAMES.intersection(path.parts):
            continue
        try:
            if path.stat().st_size > 2_000_000:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            if regex.search(line):
                hits.append(f"{execution.workspace.display(path)}:{number}: {line.strip()[:200]}")
                if len(hits) >= max_results:
                    break
    return hits


__all__ = ["ExecError", "build_file_tools"]
