"""P2-2 工作日志工具：write_worklog 落盘布局与错误路径。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from universal_agent.kernel.clock import FrozenClock
from universal_agent.memory.worklog import WORKLOG_DIR_REL, build_worklog_tools
from universal_agent.tool.execution.local import LocalExecution, Workspace
from universal_agent.tool.types import ToolContext, ToolDefinition

FIXED = datetime(2026, 6, 19, 8, 30, 15, tzinfo=UTC)


def _env(tmp_path: Path) -> tuple[Path, dict[str, ToolDefinition], ToolContext]:
    root = tmp_path / "ws"
    root.mkdir()
    execution = LocalExecution(Workspace(root))
    tools = {tool.name: tool for tool in build_worklog_tools(clock=FrozenClock(FIXED))}
    ctx = ToolContext(session_id="s_log", turn=0, step=0, services={"execution": execution})
    return root, tools, ctx


@pytest.mark.asyncio
async def test_write_worklog_layout_and_append(tmp_path: Path) -> None:
    root, tools, ctx = _env(tmp_path)
    local = FIXED.astimezone()
    year_dir = local.strftime("%Y")
    month_dir = local.strftime("%m")
    day_name = local.strftime("%Y-%m-%d") + ".md"
    day_rel = f"{WORKLOG_DIR_REL}/{year_dir}/{month_dir}/{day_name}"

    outcome = await tools["write_worklog"].handler(
        ctx, tools["write_worklog"].args_model(title="修复搜索跳转", summary="定位并修复")
    )
    assert outcome.is_error is not True
    assert outcome.value["path"] == day_rel
    assert "已记录工作日志" in outcome.content

    day_path = root / day_rel
    body = day_path.read_text(encoding="utf-8")
    assert "修复搜索跳转" in body
    assert "- 定位并修复" in body

    month_index = (root / WORKLOG_DIR_REL / year_dir / month_dir / "INDEX.md").read_text(
        encoding="utf-8"
    )
    assert "修复搜索跳转" in month_index
    assert f"./{day_name}" in month_index

    root_index = (root / WORKLOG_DIR_REL / "INDEX.md").read_text(encoding="utf-8")
    month_stamp = local.strftime("%Y-%m")
    assert root_index.count(month_stamp) == 1
    assert root_index.startswith("# AI 工作日志")

    second = await tools["write_worklog"].handler(
        ctx,
        tools["write_worklog"].args_model(
            title="补充回归测试：" + "很长的标题" * 12, summary="第二行\n换行折叠"
        ),
    )
    assert second.is_error is not True
    # 同月不再重复根索引行
    root_index = (root / WORKLOG_DIR_REL / "INDEX.md").read_text(encoding="utf-8")
    assert root_index.count(month_stamp) == 1
    month_index = (root / WORKLOG_DIR_REL / year_dir / month_dir / "INDEX.md").read_text(
        encoding="utf-8"
    )
    assert len(month_index.strip().splitlines()) == 2
    assert "…" in month_index
    body = day_path.read_text(encoding="utf-8")
    assert "- 第二行 换行折叠" in body


@pytest.mark.asyncio
async def test_write_worklog_blank_title_rejected(tmp_path: Path) -> None:
    _root, tools, ctx = _env(tmp_path)
    outcome = await tools["write_worklog"].handler(
        ctx, tools["write_worklog"].args_model(title="   ", summary="x")
    )
    assert outcome.is_error is True
    assert "标题为空" in outcome.content


@pytest.mark.asyncio
async def test_write_worklog_without_execution_is_unavailable(tmp_path: Path) -> None:
    _root, tools, _ctx = _env(tmp_path)
    bare = ToolContext(session_id="s_log", turn=0, step=0)
    outcome = await tools["write_worklog"].handler(
        bare, tools["write_worklog"].args_model(title="无工作区")
    )
    assert outcome.is_error is True
    assert outcome.code == "unavailable"
