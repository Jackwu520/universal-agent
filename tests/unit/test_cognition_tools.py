"""P2-2 认知卷工具：cognition_read / cognition_edit / cognition_status。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from universal_agent.memory.cognition import (
    CognitionEntryInput,
    build_cognition_tools,
)
from universal_agent.tool.execution.local import LocalExecution, Workspace
from universal_agent.tool.types import ToolContext, ToolDefinition


def _env(tmp_path: Path) -> tuple[Path, dict[str, ToolDefinition], ToolContext]:
    root = tmp_path / "ws"
    root.mkdir()
    execution = LocalExecution(Workspace(root))
    tools = {tool.name: tool for tool in build_cognition_tools()}
    ctx = ToolContext(session_id="s_cog", turn=0, step=0, services={"execution": execution})
    return root, tools, ctx


@pytest.mark.asyncio
async def test_empty_read_gives_guide(tmp_path: Path) -> None:
    _root, tools, ctx = _env(tmp_path)
    outcome = await tools["cognition_read"].handler(ctx, tools["cognition_read"].args_model())
    assert outcome.is_error is not True
    assert "cognition_edit" in outcome.content
    assert outcome.value == {"count": 0, "entries": []}


@pytest.mark.asyncio
async def test_edit_add_read_filter_and_remove(tmp_path: Path) -> None:
    root, tools, ctx = _env(tmp_path)
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")

    added = await tools["cognition_edit"].handler(
        ctx,
        tools["cognition_edit"].args_model(
            op="add",
            entries=[
                CognitionEntryInput(
                    path="src/app.py", layer="F", label="入口", summary="主程序入口"
                ),
                CognitionEntryInput(
                    path="src",
                    layer="S",
                    label="源码",
                    summary="全部源码",
                    source="src=src/app.py:1",
                ),
            ],
        ),
    )
    assert added.is_error is not True
    assert added.value["added"] == 2
    index = json.loads((root / ".ua" / "cognition" / "index.json").read_text("utf-8"))
    assert set(index["entries"]) == {"src/app.py", "src"}
    assert index["entries"]["src/app.py"]["fingerprint"].startswith("file:")

    path_map = await tools["cognition_read"].handler(ctx, tools["cognition_read"].args_model())
    assert "src/app.py" in path_map.content
    assert "入口" in path_map.content

    by_label = await tools["cognition_read"].handler(
        ctx, tools["cognition_read"].args_model(labels=["入口"])
    )
    assert by_label.value["paths"] == ["src/app.py"]

    by_query = await tools["cognition_read"].handler(
        ctx, tools["cognition_read"].args_model(query="主程序")
    )
    assert by_query.value["paths"] == ["src/app.py"]

    mismatch = await tools["cognition_read"].handler(
        ctx, tools["cognition_read"].args_model(query="不存在的词")
    )
    assert mismatch.value == {"count": 0}

    updated = await tools["cognition_edit"].handler(
        ctx,
        tools["cognition_edit"].args_model(
            op="update",
            entries=[
                CognitionEntryInput(path="src/app.py", layer="F", label="入口", summary="新摘要")
            ],
        ),
    )
    assert updated.value["updated"] == 1

    removed = await tools["cognition_edit"].handler(
        ctx,
        tools["cognition_edit"].args_model(op="remove", entries=[CognitionEntryInput(path="src")]),
    )
    assert removed.value["removed"] == 1
    index = json.loads((root / ".ua" / "cognition" / "index.json").read_text("utf-8"))
    assert set(index["entries"]) == {"src/app.py"}


@pytest.mark.asyncio
async def test_edit_validation_errors(tmp_path: Path) -> None:
    root, tools, ctx = _env(tmp_path)
    (root / "a.txt").write_text("x", encoding="utf-8")

    s_without_src = await tools["cognition_edit"].handler(
        ctx,
        tools["cognition_edit"].args_model(
            op="add",
            entries=[CognitionEntryInput(path="a.txt", layer="S", label="总结", summary="s")],
        ),
    )
    assert s_without_src.is_error is True
    assert "src=" in s_without_src.content
    # 全部失败时不落盘
    assert not (root / ".ua" / "cognition" / "index.json").exists()

    add_first = await tools["cognition_edit"].handler(
        ctx,
        tools["cognition_edit"].args_model(
            op="add", entries=[CognitionEntryInput(path="a.txt", label="文件", summary="x")]
        ),
    )
    assert add_first.is_error is not True

    duplicate = await tools["cognition_edit"].handler(
        ctx,
        tools["cognition_edit"].args_model(
            op="add", entries=[CognitionEntryInput(path="a.txt", label="文件", summary="x")]
        ),
    )
    assert duplicate.is_error is True
    assert "update" in duplicate.content

    update_missing = await tools["cognition_edit"].handler(
        ctx,
        tools["cognition_edit"].args_model(
            op="update", entries=[CognitionEntryInput(path="missing.txt", label="x")]
        ),
    )
    assert update_missing.is_error is True

    no_entries = await tools["cognition_edit"].handler(
        ctx, tools["cognition_edit"].args_model(op="add")
    )
    assert no_entries.is_error is True


def test_entry_rejects_escaping_path() -> None:
    with pytest.raises(ValidationError):
        CognitionEntryInput(path="../outside.txt", label="x")
    with pytest.raises(ValidationError):
        CognitionEntryInput(path="/etc/passwd", label="x")


@pytest.mark.asyncio
async def test_status_baseline_missing_stale_orphan(tmp_path: Path) -> None:
    root, tools, ctx = _env(tmp_path)
    (root / "a.txt").write_text("aaa", encoding="utf-8")
    (root / "b.txt").write_text("bbb", encoding="utf-8")

    await tools["cognition_edit"].handler(
        ctx,
        tools["cognition_edit"].args_model(
            op="add",
            entries=[CognitionEntryInput(path="a.txt", label="A", summary="a")],
        ),
    )

    first = await tools["cognition_status"].handler(ctx, tools["cognition_status"].args_model())
    assert first.is_error is not True
    assert first.value["unbaselined"] is True
    assert first.value["missing"] == []
    assert first.value["stale"] == []
    assert first.value["orphans"] == ["b.txt"]
    assert first.value["orphan_count"] == 1
    assert first.value["needs_reread"] is False
    assert first.value["fingerprint"]
    assert 0 <= first.value["chars"] <= 24000

    second = await tools["cognition_status"].handler(
        ctx, tools["cognition_status"].args_model(verbose=True)
    )
    assert second.value["unbaselined"] is False

    (root / "a.txt").write_text("changed content", encoding="utf-8")
    stale = await tools["cognition_status"].handler(ctx, tools["cognition_status"].args_model())
    assert stale.value["stale"] == ["a.txt"]
    assert stale.value["needs_reread"] is True

    (root / "a.txt").unlink()
    missing = await tools["cognition_status"].handler(ctx, tools["cognition_status"].args_model())
    assert missing.value["missing"] == ["a.txt"]
    assert missing.value["needs_reread"] is True


@pytest.mark.asyncio
async def test_edit_ignore_replaces_patterns(tmp_path: Path) -> None:
    root, tools, ctx = _env(tmp_path)
    (root / "skip.log").write_text("x", encoding="utf-8")
    (root / "keep.txt").write_text("x", encoding="utf-8")

    outcome = await tools["cognition_edit"].handler(
        ctx,
        tools["cognition_edit"].args_model(op="update", ignore=["*.log"]),
    )
    assert outcome.is_error is not True
    index = json.loads((root / ".ua" / "cognition" / "index.json").read_text("utf-8"))
    assert index["ignore"] == ["*.log"]

    status = await tools["cognition_status"].handler(
        ctx, tools["cognition_status"].args_model(verbose=True)
    )
    assert "skip.log" not in status.value["orphans"]
    assert "keep.txt" in status.value["orphans"]


@pytest.mark.asyncio
async def test_tools_require_execution_service(tmp_path: Path) -> None:
    _root, tools, _ctx = _env(tmp_path)
    bare = ToolContext(session_id="s_cog", turn=0, step=0)
    with pytest.raises(LookupError):
        await tools["cognition_status"].handler(bare, tools["cognition_status"].args_model())
