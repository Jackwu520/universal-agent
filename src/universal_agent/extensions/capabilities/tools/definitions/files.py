"""文件类内置工具。

共同约束：所有路径都过 `LocalExecution`（内含工作区监狱），工具本身不拼绝对路径。
`read_file` 返回带行号的内容——模型要能精确引用行，否则 `edit_file` 只能靠模糊匹配猜。
"""

from __future__ import annotations

import asyncio
import re

from pydantic import BaseModel, Field

from universal_agent.agent.intelligence.contracts.types import JsonValue
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.extensions.capabilities.contracts.types import (
    ResultPolicy,
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.platform.infrastructure.execution.local import ExecError, LocalExecution
from universal_agent.security.policy.permission import DangerLevel

MAX_READ_LINES = 2000
# `.ua` 是运行数据（会话、记忆、落盘的大输出）。它不是项目内容，被 grep 扫到只会
# 让"搜一下这个符号"返回一堆工具自己的日志。
_SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    ".ua",
}


class ReadFileArgs(BaseModel):
    path: str = Field(description="相对工作区根目录的文件路径")
    offset: int = Field(
        default=1, ge=1, description="起始行号（1 基）；续读时设为上次读到的下一行"
    )
    limit: int = Field(
        default=600,
        ge=1,
        le=MAX_READ_LINES,
        description=f"本次最多读取的行数（1~{MAX_READ_LINES}）。超限会标注截断，用 offset 续读。",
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


def build_file_tools(execution: LocalExecution) -> list[ToolDefinition]:
    async def read_file(ctx: ToolContext, args: ReadFileArgs) -> ToolOutcome:
        text, truncated = await execution.read_text(args.path, limit=400_000)
        lines = text.splitlines()
        window = lines[args.offset - 1 : args.offset - 1 + args.limit]
        if not window:
            return ToolOutcome(
                content=f"{args.path} has {len(lines)} lines; offset {args.offset} is past the end",
                is_error=True,
                code=str(ErrorCode.TOOL_INVALID_ARGUMENTS),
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
        size = await execution.write_text(args.path, args.content)
        return ToolOutcome(content=f"wrote {size} bytes to {args.path}", value={"bytes": size})

    async def edit_file(ctx: ToolContext, args: EditFileArgs) -> ToolOutcome:
        text, _ = await execution.read_text(args.path, limit=4_000_000)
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
        updated = text.replace(args.old_string, args.new_string, -1 if args.replace_all else 1)
        await execution.write_text(args.path, updated)
        replaced = count if args.replace_all else 1
        return ToolOutcome(
            content=f"replaced {replaced} occurrence(s)", value={"replacements": replaced}
        )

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
                "读取工作区内文件，返回带行号的内容。大文件用 offset/limit 分页："
                f"单次最多 {MAX_READ_LINES} 行、约 400000 字符，超出会标注截断，"
                "按提示增大 offset 续读。原文始终可回查。"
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
        if _SKIP_DIRS.intersection(path.parts):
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
