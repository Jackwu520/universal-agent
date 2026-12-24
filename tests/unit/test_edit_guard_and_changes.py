"""P0 开发闭环：编辑前观察守卫、编辑结果 diff、变更台账与回滚工具。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from universal_agent.kernel.errors import ErrorCode
from universal_agent.tool.definitions.changes import RevertChangeArgs, build_change_tools
from universal_agent.tool.definitions.edit_guard import ReadObservation
from universal_agent.tool.definitions.files import (
    EditFileArgs,
    ReadFileArgs,
    WriteFileArgs,
    build_file_tools,
)
from universal_agent.tool.execution.changes import (
    DIFF_MAX_CHARS,
    ChangeJournal,
    unified_diff_text,
)
from universal_agent.tool.execution.local import ExecError, LocalExecution, Workspace
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome


def _ctx(session: str = "s1") -> ToolContext:
    return ToolContext(session_id=session, turn=1, step=1)


def _tools(
    tmp_path: Path,
    *,
    journal_root: Path | None = None,
) -> tuple[dict[str, ToolDefinition], ChangeJournal | None]:
    (tmp_path / "ws").mkdir(parents=True, exist_ok=True)
    workspace = Workspace(tmp_path / "ws")
    execution = LocalExecution(workspace)
    observation = ReadObservation()
    journal = ChangeJournal(journal_root, workspace=workspace) if journal_root else None
    definitions = [
        *build_file_tools(execution, observation=observation, changes=journal),
        *build_change_tools(execution, journal, observation=observation),
    ]
    return {tool.name: tool for tool in definitions}, journal


def _run(tool: ToolDefinition, ctx: ToolContext, args: object) -> ToolOutcome:
    return asyncio.run(tool.handler(ctx, args))


# —— 观察守卫 ——


def test_edit_requires_read_in_same_session(tmp_path: Path) -> None:
    tools, _ = _tools(tmp_path)
    target = tmp_path / "ws" / "a.txt"
    target.write_text("hello world\n", encoding="utf-8")

    denied = _run(
        tools["edit_file"], _ctx(), EditFileArgs(path="a.txt", old_string="world", new_string="x")
    )
    assert denied.is_error
    assert denied.code == str(ErrorCode.FS_NOT_OBSERVED)
    assert "read_file" in denied.content
    assert target.read_text(encoding="utf-8") == "hello world\n"

    read = _run(tools["read_file"], _ctx(), ReadFileArgs(path="a.txt"))
    assert not read.is_error
    edited = _run(
        tools["edit_file"], _ctx(), EditFileArgs(path="a.txt", old_string="world", new_string="x")
    )
    assert not edited.is_error
    assert edited.value is not None and edited.value["replacements"] == 1
    assert target.read_text(encoding="utf-8") == "hello x\n"


def test_edit_rejected_when_file_changed_after_read(tmp_path: Path) -> None:
    tools, _ = _tools(tmp_path)
    target = tmp_path / "ws" / "a.txt"
    target.write_text("hello world\n", encoding="utf-8")
    _run(tools["read_file"], _ctx(), ReadFileArgs(path="a.txt"))
    target.write_text("hello world (changed)\n", encoding="utf-8")

    stale = _run(
        tools["edit_file"], _ctx(), EditFileArgs(path="a.txt", old_string="world", new_string="x")
    )
    assert stale.is_error
    assert stale.code == str(ErrorCode.FS_STALE_VERSION)
    assert target.read_text(encoding="utf-8") == "hello world (changed)\n"


def test_observation_is_isolated_between_sessions(tmp_path: Path) -> None:
    tools, _ = _tools(tmp_path)
    target = tmp_path / "ws" / "a.txt"
    target.write_text("one\n", encoding="utf-8")
    _run(tools["read_file"], _ctx("s1"), ReadFileArgs(path="a.txt"))

    other = _run(
        tools["edit_file"],
        _ctx("s2"),
        EditFileArgs(path="a.txt", old_string="one", new_string="two"),
    )
    assert other.is_error
    assert other.code == str(ErrorCode.FS_NOT_OBSERVED)


def test_edit_after_write_does_not_require_reread(tmp_path: Path) -> None:
    tools, _ = _tools(tmp_path)
    written = _run(tools["write_file"], _ctx(), WriteFileArgs(path="new.txt", content="alpha\n"))
    assert not written.is_error
    assert written.value is not None and written.value["created"] is True

    edited = _run(
        tools["edit_file"],
        _ctx(),
        EditFileArgs(path="new.txt", old_string="alpha", new_string="beta"),
    )
    assert not edited.is_error
    assert (tmp_path / "ws" / "new.txt").read_text(encoding="utf-8") == "beta\n"


def test_write_new_file_is_not_blocked_but_overwrite_requires_read(tmp_path: Path) -> None:
    tools, _ = _tools(tmp_path)
    existing = tmp_path / "ws" / "existing.txt"
    existing.write_text("old\n", encoding="utf-8")

    denied = _run(tools["write_file"], _ctx(), WriteFileArgs(path="existing.txt", content="new\n"))
    assert denied.is_error
    assert denied.code == str(ErrorCode.FS_NOT_OBSERVED)
    assert existing.read_text(encoding="utf-8") == "old\n"

    _run(tools["read_file"], _ctx(), ReadFileArgs(path="existing.txt"))
    ok = _run(tools["write_file"], _ctx(), WriteFileArgs(path="existing.txt", content="new\n"))
    assert not ok.is_error
    assert ok.value is not None and ok.value["created"] is False
    assert existing.read_text(encoding="utf-8") == "new\n"


def test_edit_diagnostic_order_keeps_missing_and_ambiguous_messages(tmp_path: Path) -> None:
    """唯一匹配检查先于守卫：未读时仍先报 not found / matches N times。"""
    tools, _ = _tools(tmp_path)
    target = tmp_path / "ws" / "d.txt"
    target.write_text("x x\n", encoding="utf-8")

    missing = _run(
        tools["edit_file"], _ctx(), EditFileArgs(path="d.txt", old_string="zzz", new_string="y")
    )
    assert missing.is_error and "not found" in missing.content

    ambiguous = _run(
        tools["edit_file"], _ctx(), EditFileArgs(path="d.txt", old_string="x", new_string="y")
    )
    assert ambiguous.is_error and "matches 2 times" in ambiguous.content


# —— diff ——


def test_edit_file_returns_unified_diff_in_value(tmp_path: Path) -> None:
    tools, _ = _tools(tmp_path)
    target = tmp_path / "ws" / "code.py"
    target.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    _run(tools["read_file"], _ctx(), ReadFileArgs(path="code.py"))

    edited = _run(
        tools["edit_file"],
        _ctx(),
        EditFileArgs(path="code.py", old_string="b = 2", new_string="b = 20"),
    )
    assert not edited.is_error
    assert edited.value is not None
    diff = edited.value["diff"]
    assert isinstance(diff, str)
    assert "--- a/code.py" in diff and "+++ b/code.py" in diff
    assert "-b = 2" in diff and "+b = 20" in diff
    assert edited.value["diff_truncated"] is False
    assert edited.value["replacements"] == 1


def test_write_file_new_file_diff_marks_all_lines_added(tmp_path: Path) -> None:
    tools, _ = _tools(tmp_path)
    written = _run(
        tools["write_file"], _ctx(), WriteFileArgs(path="fresh.txt", content="one\ntwo\n")
    )
    assert written.value is not None
    diff = written.value["diff"]
    assert isinstance(diff, str)
    assert "+++ b/fresh.txt" in diff
    assert "+one" in diff and "+two" in diff
    assert written.value["diff_truncated"] is False


def test_unified_diff_truncates_at_limit() -> None:
    before = "old\n" * 5000
    after = "new\n" * 5000
    text, truncated = unified_diff_text(before, after, path="big.txt")
    assert truncated is True
    assert len(text) == DIFF_MAX_CHARS


def test_unified_diff_empty_when_unchanged() -> None:
    assert unified_diff_text("same\n", "same\n", path="a.txt") == ("", False)


# —— 变更台账与回滚 ——


def test_write_edit_and_revert_roundtrip(tmp_path: Path) -> None:
    tools, journal = _tools(tmp_path, journal_root=tmp_path / "changes")
    assert journal is not None
    created = _run(tools["write_file"], _ctx(), WriteFileArgs(path="note.txt", content="v1\n"))
    assert created.value is not None
    first_id = created.value["change_id"]
    assert isinstance(first_id, str) and first_id.startswith("chg_")
    assert f"(change {first_id})" in created.content

    edited = _run(
        tools["edit_file"], _ctx(), EditFileArgs(path="note.txt", old_string="v1", new_string="v2")
    )
    assert edited.value is not None
    second_id = edited.value["change_id"]
    assert second_id != first_id
    target = tmp_path / "ws" / "note.txt"
    assert target.read_text(encoding="utf-8") == "v2\n"

    reverted = _run(tools["revert_change"], _ctx(), RevertChangeArgs(change_id=second_id))
    assert not reverted.is_error
    assert reverted.value is not None and reverted.value["removed"] is False
    assert target.read_text(encoding="utf-8") == "v1\n"

    # 回滚掉最初的新建：文件被删除。
    removed = _run(tools["revert_change"], _ctx(), RevertChangeArgs(change_id=first_id))
    assert not removed.is_error
    assert removed.value is not None and removed.value["removed"] is True
    assert not target.exists()


def test_revert_refuses_when_file_changed_after_change(tmp_path: Path) -> None:
    tools, _ = _tools(tmp_path, journal_root=tmp_path / "changes")
    created = _run(tools["write_file"], _ctx(), WriteFileArgs(path="note.txt", content="v1\n"))
    assert created.value is not None
    change_id = created.value["change_id"]
    target = tmp_path / "ws" / "note.txt"
    target.write_text("manual edit\n", encoding="utf-8")

    refused = _run(tools["revert_change"], _ctx(), RevertChangeArgs(change_id=change_id))
    assert refused.is_error
    assert refused.code == str(ErrorCode.FS_STALE_VERSION)
    assert target.read_text(encoding="utf-8") == "manual edit\n"

    forced = _run(tools["revert_change"], _ctx(), RevertChangeArgs(change_id=change_id, force=True))
    assert not forced.is_error
    assert forced.value is not None and forced.value["removed"] is True
    assert not target.exists()


def test_revert_unknown_or_malformed_change_id(tmp_path: Path) -> None:
    tools, _ = _tools(tmp_path, journal_root=tmp_path / "changes")
    missing = _run(tools["revert_change"], _ctx(), RevertChangeArgs(change_id="chg_000000000000"))
    assert missing.is_error
    assert missing.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)

    traversal = _run(tools["revert_change"], _ctx(), RevertChangeArgs(change_id="../../outside"))
    assert traversal.is_error
    assert traversal.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)


def test_change_journal_root_must_be_outside_workspace(tmp_path: Path) -> None:
    workspace_root = tmp_path / "ws"
    workspace_root.mkdir()
    workspace = Workspace(workspace_root)
    journal = ChangeJournal(workspace_root / "inside-changes", workspace=workspace)
    tools = {
        tool.name: tool for tool in build_file_tools(LocalExecution(workspace), changes=journal)
    }
    with pytest.raises(ExecError, match="outside the workspace"):
        _run(tools["write_file"], _ctx(), WriteFileArgs(path="a.txt", content="x\n"))


def test_change_tools_unavailable_without_journal(tmp_path: Path) -> None:
    tools, _ = _tools(tmp_path)
    outcome = _run(tools["revert_change"], _ctx(), RevertChangeArgs(change_id="chg_000000000000"))
    assert outcome.is_error
    assert "not configured" in outcome.content
