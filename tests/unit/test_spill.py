"""大输出落盘（spill）的契约。

三件必须成立的事：

1. 超长结果**全文**落到磁盘，回给模型的只是预览 + 定位符；
2. 落盘失败时**保留原始文本**（模型宁可看到被截断的内容，也不能什么都拿不到）；
3. 不超长的结果一个字都不变——否则每条工具结果都多一段噪音。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from pydantic import BaseModel

from universal_agent.kernel.clock import SystemClock
from universal_agent.model.types import ToolCallBlock
from universal_agent.security.permission import (
    DangerLevel,
    PermissionMode,
    Policy,
)
from universal_agent.tool.execution.local import (
    LocalExecution,
    Workspace,
)
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import ToolRegistry
from universal_agent.tool.spill import SpillStore
from universal_agent.tool.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)


class DumpArgs(BaseModel):
    size: int = 20_000


def build(tmp_path: Path, *, spill_root: Path | None = None) -> ToolExecutor:
    async def dump(ctx: ToolContext, args: DumpArgs) -> ToolOutcome:
        text = "\n".join(f"line {i:05d} " + "x" * 40 for i in range(args.size // 50))
        return ToolOutcome(content=text, value={"rows": args.size // 50})

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="dump",
            description="emit a lot of text",
            args_model=DumpArgs,
            handler=dump,
            danger=DangerLevel.READ,
        )
    )
    store = SpillStore(
        spill_root or (tmp_path / ".ua" / "spill"),
        workspace_root=tmp_path,
        max_inline_chars=500,
        preview_lines=5,
    )
    return ToolExecutor(
        registry,
        Policy(mode=PermissionMode.ALLOW),
        clock=SystemClock(),
        spill=store,
    )


def ctx() -> ToolContext:
    return ToolContext(session_id="s_test", turn=1, step=1)


async def test_oversized_output_is_spilled(tmp_path: Path) -> None:
    executor = build(tmp_path)
    run = await executor.run(ToolCallBlock(id="c1", name="dump", arguments={"size": 20_000}), ctx())

    assert run.outcome.is_error is False
    text = run.outcome.content
    assert "全文已落盘" in text
    # 预览是前若干行，不是开头的一整段原文。
    assert "line 00000" in text
    assert "line 00399" not in text

    payload = run.outcome.value
    assert isinstance(payload, dict)
    spill = payload["$spill"]
    assert isinstance(spill, dict)
    path = tmp_path / str(spill["path"])
    assert path.is_file()
    # 落盘的是全文：行数对得上，没有被截断。
    assert len(path.read_text(encoding="utf-8").splitlines()) == 400


async def test_small_output_is_untouched(tmp_path: Path) -> None:
    executor = build(tmp_path)
    run = await executor.run(ToolCallBlock(id="c1", name="dump", arguments={"size": 200}), ctx())
    assert "全文已落盘" not in run.outcome.content
    assert run.outcome.value == {"rows": 4}


async def test_spill_failure_keeps_original(tmp_path: Path) -> None:
    """落盘失败不能变成"什么都没拿到"：磁盘满、权限、路径过长都是真实故障。"""
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    executor = build(tmp_path, spill_root=blocked / "spill")

    run = await executor.run(ToolCallBlock(id="c1", name="dump", arguments={"size": 20_000}), ctx())

    assert run.outcome.is_error is False
    assert "全文已落盘" not in run.outcome.content
    assert "line 00000" in run.outcome.content
    assert run.outcome.value == {"rows": 400}


async def test_spilled_path_is_readable_through_workspace(tmp_path: Path) -> None:
    """模型能直接用 read_file 读回：这是把 spill 放在工作区内的唯一理由。"""
    executor = build(tmp_path)
    run = await executor.run(ToolCallBlock(id="c1", name="dump", arguments={"size": 6_000}), ctx())
    value = run.outcome.value
    assert isinstance(value, dict)
    relative = str(value["$spill"]["path"])  # type: ignore[index]

    execution = LocalExecution(Workspace(tmp_path), max_output_chars=10_000)
    text, _ = await execution.read_text(relative, limit=100_000)
    assert "line 00000" in text
    assert relative.startswith(".ua/spill/")


async def test_executor_without_spill_keeps_behaviour(tmp_path: Path) -> None:
    """不装 spill 时行为与之前完全一致——这是所有现有测试的前提。"""

    async def dump(ctx: ToolContext, args: DumpArgs) -> ToolOutcome:
        return ToolOutcome(content="x" * 2_000, value={"rows": 1})

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(name="dump", description="d", args_model=DumpArgs, handler=dump)
    )
    executor = ToolExecutor(registry, Policy(mode=PermissionMode.ALLOW), clock=SystemClock())
    run = await executor.run(ToolCallBlock(id="c1", name="dump", arguments={"size": 1}), ctx())
    assert run.outcome.content == "x" * 2_000
    assert run.outcome.value == {"rows": 1}


def test_read_file_is_not_spillable(tmp_path: Path) -> None:
    """可分页的工具不该落盘：否则"读全文 → 又被落盘"会死循环，
    模型永远拿不到它要的那一段。"""
    from universal_agent.bootstrap.application import build_default_tools
    from universal_agent.tool.execution.local import (
        LocalExecution,
        Workspace,
    )

    tools = {tool.name: tool for tool in build_default_tools(LocalExecution(Workspace(tmp_path)))}
    assert tools["read_file"].spillable is False
    assert tools["shell"].spillable is True
    # 没有这项声明的工具默认落盘——fail-open 而不是 fail-closed：
    # 漏声明的后果是多一次落盘，而不是上下文被 200 KB 撑爆。
    assert tools["grep"].spillable is True


def test_spill_write_is_atomic_and_leaves_no_partial_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """spill 落盘改走原子写：替换中断不留半截文件与临时文件，失败仍回 None。"""
    store = SpillStore(tmp_path / ".ua" / "spill", workspace_root=tmp_path, max_inline_chars=10)
    content = "长文本" * 20
    ref = asyncio.run(store.write(content, session_id="s1", call_id="c1", tool="grep"))
    assert ref is not None
    target = tmp_path / ref.path
    assert target.read_text(encoding="utf-8") == content
    folder = target.parent
    assert [p.name for p in folder.iterdir() if ".tmp." in p.name] == []

    real_replace = os.replace

    def fail_replace(src: object, dst: object) -> None:
        if ".tmp." in Path(str(src)).name:
            raise PermissionError("simulated replace contention")
        real_replace(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", fail_replace)
    failed = asyncio.run(store.write(content, session_id="s1", call_id="c2", tool="grep"))
    assert failed is None
    assert not (folder / "c2__grep.txt").exists()
    assert [p.name for p in folder.iterdir() if ".tmp." in p.name] == []
    assert target.read_text(encoding="utf-8") == content
