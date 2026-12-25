"""工作日志工具（P2-2）：`write_worklog`。

布局（与 CaDt 的 `.cadt/logs/` 三层层级一致，落在工作区 `.ua/logs/` 下）：

- `.ua/logs/INDEX.md`：第 1 层，每月一行，指向对应月份索引；
- `.ua/logs/YYYY/MM/INDEX.md`：第 2 层，每条记录一行（日期 + 短标题）；
- `.ua/logs/YYYY/MM/YYYY-MM-DD.md`：条目正文（时间 + 标题 + 摘要）。

只存「标题 + 摘要」，不存正文与敏感值；追加式写入，进程内锁串行。
日志目录在工作区 `.ua/` 下，cognition 的默认忽略规则已覆盖 `.ua/**`。
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field

from universal_agent.kernel.clock import Clock, SystemClock
from universal_agent.security.permission import DangerLevel
from universal_agent.tool.execution.local import LocalExecution
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome

WORKLOG_DIR_REL = ".ua/logs"
TITLE_MAX = 120
SUMMARY_MAX = 500
INDEX_TITLE_MAX = 48

_WORKLOG_LOCK = threading.Lock()
_BREAK_CHARS = "：，、；。 :,;"


def _single_line(text: str, limit: int) -> str:
    """换行折叠为空格，按字符数截断（多字节安全）。"""
    value = " ".join(text.replace("\r", "\n").split())
    return value[:limit]


def _index_title(title: str, limit: int = INDEX_TITLE_MAX) -> str:
    """月份索引里的短标题：超长优先在断句点截断，太靠前则硬截并补省略号。"""
    if len(title) <= limit:
        return title
    head = title[:limit]
    cut = -1
    for index in range(len(head) - 1, -1, -1):
        if head[index] in _BREAK_CHARS:
            cut = index
            break
    if cut >= limit // 2:
        return head[:cut].rstrip() + "…"
    return head.rstrip() + "…"


def _append_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()


def _append_entry(root: Path, now: datetime, title: str, summary: str) -> Path:
    """阻塞式追加一条记录（调用方在 to_thread 中以 `_WORKLOG_LOCK` 串行）。"""
    log_dir = root / WORKLOG_DIR_REL
    year = now.strftime("%Y")
    month = now.strftime("%m")
    month_dir = log_dir / year / month
    day_name = now.strftime("%Y-%m-%d") + ".md"
    day_path = month_dir / day_name

    entry = "## " + now.strftime("%H:%M:%S") + " " + title + "\n\n"
    if summary:
        entry += "- " + summary + "\n\n"
    _append_text(day_path, entry)

    line = (
        "- " + now.strftime("%m-%d %H:%M") + " " + _index_title(title) + "（./" + day_name + "）\n"
    )
    _append_text(month_dir / "INDEX.md", line)

    root_index = log_dir / "INDEX.md"
    month_stamp = now.strftime("%Y-%m")
    month_line = "- " + month_stamp + "（./" + year + "/" + month + "/INDEX.md）\n"
    existing = ""
    if root_index.exists():
        try:
            existing = root_index.read_text(encoding="utf-8")
        except OSError:
            existing = ""
    if not any(item.strip().startswith("- " + month_stamp) for item in existing.splitlines()):
        if not existing:
            month_line = "# AI 工作日志\n\n" + month_line
        _append_text(root_index, month_line)
    return day_path


class WriteWorklogArgs(BaseModel):
    title: str = Field(
        min_length=1,
        max_length=TITLE_MAX,
        description="一句话标题（建议 ≤40 字，只写做了什么与结果；会进月索引）",
    )
    summary: str = Field(
        default="",
        max_length=SUMMARY_MAX,
        description="细节摘要（建议 ≤300 字：怎么做的、结果、待办；只进当日正文，不进索引）",
    )


def build_worklog_tools(*, clock: Clock | None = None) -> list[ToolDefinition]:
    """装配 `write_worklog`；日志落盘到当前工作区的 `.ua/logs/`。"""
    tick = clock if clock is not None else SystemClock()

    async def write_worklog(ctx: ToolContext, args: WriteWorklogArgs) -> ToolOutcome:
        execution = ctx.optional("execution", LocalExecution)
        if execution is None:
            return ToolOutcome(
                content="没有可用的工作区，无法写工作日志",
                is_error=True,
                code="unavailable",
            )
        title = _single_line(args.title, TITLE_MAX)
        if not title:
            return ToolOutcome(content="日志标题为空", is_error=True)
        summary = _single_line(args.summary, SUMMARY_MAX)
        raw_now = tick.now()
        now = raw_now.astimezone() if raw_now.tzinfo is not None else raw_now
        root = execution.workspace.root
        try:
            day_path = await asyncio.to_thread(_write_locked, root, now, title, summary)
        except OSError as exc:
            return ToolOutcome(
                content=f"写工作日志失败：{exc}",
                is_error=True,
                code="io_error",
            )
        rel = day_path.relative_to(root).as_posix()
        index_rel = WORKLOG_DIR_REL + "/INDEX.md"
        return ToolOutcome(
            content=f"已记录工作日志：{rel}（索引见 {index_rel}）",
            value={
                "path": rel,
                "index": index_rel,
                "date": now.strftime("%Y-%m-%d"),
                "title": title,
            },
        )

    return [
        ToolDefinition(
            name="write_worklog",
            description=(
                "任务完成、修复问题或做出关键决定后追加一条工作日志：标题（≤40 字）进月索引，"
                "摘要（≤300 字）进当日正文。只存标题与摘要；日志文件只能用本工具追加。"
            ),
            args_model=WriteWorklogArgs,
            handler=write_worklog,
            danger=DangerLevel.WRITE,
            category="memory",
            timeout_s=10.0,
        )
    ]


def _write_locked(root: Path, now: datetime, title: str, summary: str) -> Path:
    with _WORKLOG_LOCK:
        return _append_entry(root, now, title, summary)


__all__ = [
    "INDEX_TITLE_MAX",
    "SUMMARY_MAX",
    "TITLE_MAX",
    "WORKLOG_DIR_REL",
    "WriteWorklogArgs",
    "build_worklog_tools",
]
