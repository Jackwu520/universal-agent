"""P0-B 变更卡审阅流：propose_patch 暂存 → 审阅 → apply_change / revert / 会话级撤销。"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from universal_agent.kernel.errors import ErrorCode
from universal_agent.tool.definitions.changes import (
    ApplyChangeArgs,
    ProposePatchArgs,
    RevertChangeArgs,
    build_change_tools,
)
from universal_agent.tool.definitions.edit_guard import ReadObservation
from universal_agent.tool.definitions.files import (
    EditFileArgs,
    ReadFileArgs,
    WriteFileArgs,
    build_file_tools,
)
from universal_agent.tool.execution.changes import (
    ChangeJournal,
    revert_session_changes,
)
from universal_agent.tool.execution.local import ExecError, LocalExecution, Workspace
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome


def _ctx(session: str = "s1") -> ToolContext:
    return ToolContext(session_id=session, turn=1, step=1)


def _setup(
    tmp_path: Path, *, journal_root: Path | None = None
) -> tuple[dict[str, ToolDefinition], ChangeJournal, Workspace]:
    (tmp_path / "ws").mkdir(parents=True, exist_ok=True)
    workspace = Workspace(tmp_path / "ws")
    execution = LocalExecution(workspace)
    observation = ReadObservation()
    journal = ChangeJournal(journal_root or (tmp_path / "changes"), workspace=workspace)
    definitions = [
        *build_file_tools(execution, observation=observation, changes=journal),
        *build_change_tools(execution, journal, observation=observation),
    ]
    return {tool.name: tool for tool in definitions}, journal, workspace


def _run(tool: ToolDefinition, ctx: ToolContext, args: object) -> ToolOutcome:
    return asyncio.run(tool.handler(ctx, args))


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


# —— propose_patch：只暂存、不写盘 ——


def test_propose_patch_stages_without_writing(tmp_path: Path) -> None:
    tools, journal, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "code.py"
    original = "a = 1\nb = 2\nc = 3\n"
    # 直接写字节，避免 Windows 下 write_text 把 \n 转成 \r\n 导致 sha 断言与磁盘字节不一致。
    target.write_bytes(original.encode("utf-8"))

    outcome = _run(
        tools["propose_patch"],
        _ctx(),
        ProposePatchArgs(path="code.py", old_string="b = 2", new_string="b = 20"),
    )
    assert not outcome.is_error
    assert outcome.value is not None
    change_id = outcome.value["change_id"]
    assert isinstance(change_id, str) and change_id.startswith("chg_")
    assert change_id in outcome.content
    assert "(pending)" in outcome.content
    assert outcome.value["status"] == "pending"
    assert outcome.value["path"] == "code.py"
    assert outcome.value["replacements"] == 1
    assert outcome.value["diff_truncated"] is False
    diff = outcome.value["diff"]
    assert isinstance(diff, str)
    assert "-b = 2" in diff and "+b = 20" in diff

    # 提议不落盘：磁盘内容原样，只有工作区之外的台账里多了 pending 记录与 after.bin。
    assert target.read_text(encoding="utf-8") == original
    record = journal.get(change_id)
    assert record is not None
    assert record.status == "pending"
    assert record.tool == "propose_patch"
    assert record.existed is True and record.backup is True
    assert record.sha_before == _sha(original.encode("utf-8"))
    assert record.sha_after == _sha(b"a = 1\nb = 20\nc = 3\n")
    assert journal.proposed_bytes(record) == b"a = 1\nb = 20\nc = 3\n"


def test_propose_patch_does_not_require_read_observation(tmp_path: Path) -> None:
    tools, _, _ = _setup(tmp_path)
    (tmp_path / "ws" / "note.txt").write_text("hello world\n", encoding="utf-8")
    # 没有先 read_file 也可以提议（它不改文件）；应用后由 apply_change 登记观察指纹。
    proposed = _run(
        tools["propose_patch"],
        _ctx(),
        ProposePatchArgs(path="note.txt", old_string="world", new_string="there"),
    )
    assert not proposed.is_error

    # 对照：同样是"没读过"的 edit_file 仍被观察守卫拦住。
    denied = _run(
        tools["edit_file"],
        _ctx(),
        EditFileArgs(path="note.txt", old_string="world", new_string="x"),
    )
    assert denied.is_error
    assert denied.code == str(ErrorCode.FS_NOT_OBSERVED)


def test_propose_patch_replace_all_and_validation_messages(tmp_path: Path) -> None:
    tools, _, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "d.txt"
    target.write_text("x x\n", encoding="utf-8")

    missing = _run(
        tools["propose_patch"],
        _ctx(),
        ProposePatchArgs(path="d.txt", old_string="zzz", new_string="y"),
    )
    assert missing.is_error
    assert missing.code == str(ErrorCode.TOOL_FAILED)
    assert "old_string not found in d.txt" in missing.content

    ambiguous = _run(
        tools["propose_patch"],
        _ctx(),
        ProposePatchArgs(path="d.txt", old_string="x", new_string="y"),
    )
    assert ambiguous.is_error
    assert ambiguous.code == str(ErrorCode.TOOL_FAILED)
    assert "matches 2 times" in ambiguous.content

    replaced = _run(
        tools["propose_patch"],
        _ctx(),
        ProposePatchArgs(path="d.txt", old_string="x", new_string="y", replace_all=True),
    )
    assert not replaced.is_error
    assert replaced.value is not None and replaced.value["replacements"] == 2
    assert replaced.value["replacements"] == 2
    assert target.read_text(encoding="utf-8") == "x x\n"


def test_propose_patch_missing_and_non_utf8(tmp_path: Path) -> None:
    tools, _, _ = _setup(tmp_path)
    with pytest.raises(ExecError, match="file not found"):
        _run(
            tools["propose_patch"],
            _ctx(),
            ProposePatchArgs(path="absent.txt", old_string="a", new_string="b"),
        )

    binary = tmp_path / "ws" / "blob.bin"
    binary.write_bytes(b"\xff\xfe\x00\x01")
    outcome = _run(
        tools["propose_patch"],
        _ctx(),
        ProposePatchArgs(path="blob.bin", old_string="\u00ff", new_string="b"),
    )
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert "UTF-8" in outcome.content


# —— apply_change ——


def test_apply_change_writes_content_and_marks_applied(tmp_path: Path) -> None:
    tools, journal, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "code.py"
    target.write_text("a = 1\nb = 2\n", encoding="utf-8")
    proposed = _run(
        tools["propose_patch"],
        _ctx(),
        ProposePatchArgs(path="code.py", old_string="b = 2", new_string="b = 20"),
    )
    assert proposed.value is not None
    change_id = proposed.value["change_id"]

    applied = _run(tools["apply_change"], _ctx(), ApplyChangeArgs(change_id=change_id))
    assert not applied.is_error
    assert applied.value is not None
    assert applied.value["change_id"] == change_id
    assert applied.value["path"] == "code.py"
    assert applied.value["applied"] is True
    assert applied.value["status"] == "applied"
    assert "+b = 20" in applied.value["diff"]
    assert target.read_text(encoding="utf-8") == "a = 1\nb = 20\n"
    record = journal.get(change_id)
    assert record is not None and record.status == "applied"


def test_apply_change_updates_observation_for_followup_edit(tmp_path: Path) -> None:
    tools, _, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "code.py"
    target.write_text("a = 1\nb = 2\n", encoding="utf-8")
    proposed = _run(
        tools["propose_patch"],
        _ctx(),
        ProposePatchArgs(path="code.py", old_string="b = 2", new_string="b = 20"),
    )
    assert proposed.value is not None
    _run(tools["apply_change"], _ctx(), ApplyChangeArgs(change_id=proposed.value["change_id"]))
    edited = _run(
        tools["edit_file"],
        _ctx(),
        EditFileArgs(path="code.py", old_string="b = 20", new_string="b = 200"),
    )
    assert not edited.is_error
    assert target.read_text(encoding="utf-8") == "a = 1\nb = 200\n"


def test_apply_change_rejects_when_file_changed_after_proposal(tmp_path: Path) -> None:
    tools, journal, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "code.py"
    target.write_text("a = 1\nb = 2\n", encoding="utf-8")
    proposed = _run(
        tools["propose_patch"],
        _ctx(),
        ProposePatchArgs(path="code.py", old_string="b = 2", new_string="b = 20"),
    )
    assert proposed.value is not None
    change_id = proposed.value["change_id"]
    target.write_text("external edit\n", encoding="utf-8")

    stale = _run(tools["apply_change"], _ctx(), ApplyChangeArgs(change_id=change_id))
    assert stale.is_error
    assert stale.code == str(ErrorCode.FS_STALE_VERSION)
    assert stale.value is not None and stale.value["change_id"] == change_id
    assert target.read_text(encoding="utf-8") == "external edit\n"
    record = journal.get(change_id)
    assert record is not None and record.status == "pending"


def test_apply_change_refuses_non_pending_and_unknown_or_traversal(tmp_path: Path) -> None:
    tools, journal, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "code.py"
    target.write_text("value\n", encoding="utf-8")
    proposed = _run(
        tools["propose_patch"],
        _ctx(),
        ProposePatchArgs(path="code.py", old_string="value", new_string="next"),
    )
    assert proposed.value is not None
    change_id = proposed.value["change_id"]
    first = _run(tools["apply_change"], _ctx(), ApplyChangeArgs(change_id=change_id))
    assert not first.is_error
    stored = journal.get(change_id)
    assert stored is not None

    again = _run(tools["apply_change"], _ctx(), ApplyChangeArgs(change_id=change_id))
    assert again.is_error
    assert again.code == str(ErrorCode.TOOL_FAILED)
    assert "not pending" in again.content
    assert target.read_text(encoding="utf-8") == "next\n"

    for bad in ("chg_000000000000", "../../outside", "chg_ABCDEF123456"):
        rejected = _run(tools["apply_change"], _ctx(), ApplyChangeArgs(change_id=bad))
        assert rejected.is_error
        assert rejected.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
        assert "change not found" in rejected.content


def test_apply_and_revert_are_scoped_to_owning_session(tmp_path: Path) -> None:
    tools, journal, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "code.py"
    target.write_text("value\n", encoding="utf-8")
    proposed = _run(
        tools["propose_patch"],
        _ctx("s1"),
        ProposePatchArgs(path="code.py", old_string="value", new_string="next"),
    )
    assert proposed.value is not None
    change_id = proposed.value["change_id"]

    foreign_apply = _run(tools["apply_change"], _ctx("s2"), ApplyChangeArgs(change_id=change_id))
    assert foreign_apply.is_error
    assert foreign_apply.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert target.read_text(encoding="utf-8") == "value\n"

    applied = _run(tools["apply_change"], _ctx("s1"), ApplyChangeArgs(change_id=change_id))
    assert not applied.is_error
    assert target.read_text(encoding="utf-8") == "next\n"

    foreign_revert = _run(tools["revert_change"], _ctx("s2"), RevertChangeArgs(change_id=change_id))
    assert foreign_revert.is_error
    assert foreign_revert.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert target.read_text(encoding="utf-8") == "next\n"
    record = journal.get(change_id)
    assert record is not None and record.status == "applied"


# —— 丢弃 / 回滚 ——


def test_discard_pending_change_does_not_touch_disk(tmp_path: Path) -> None:
    tools, journal, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "code.py"
    target.write_text("one\n", encoding="utf-8")
    proposed = _run(
        tools["propose_patch"],
        _ctx(),
        ProposePatchArgs(path="code.py", old_string="one", new_string="two"),
    )
    assert proposed.value is not None
    change_id = proposed.value["change_id"]

    discarded = _run(tools["revert_change"], _ctx(), RevertChangeArgs(change_id=change_id))
    assert not discarded.is_error
    assert discarded.value is not None
    assert discarded.value["discarded"] is True
    assert discarded.value["removed"] is False
    assert discarded.value["reverted"] is False
    assert target.read_text(encoding="utf-8") == "one\n"
    record = journal.get(change_id)
    assert record is not None and record.status == "discarded"

    # 丢弃后不能再应用，也不能重复回滚。
    applied = _run(tools["apply_change"], _ctx(), ApplyChangeArgs(change_id=change_id))
    assert applied.is_error
    assert applied.code == str(ErrorCode.TOOL_FAILED)
    repeated = _run(tools["revert_change"], _ctx(), RevertChangeArgs(change_id=change_id))
    assert repeated.is_error
    assert repeated.code == str(ErrorCode.TOOL_FAILED)
    assert "already been discarded" in repeated.content


def test_revert_applied_patch_restores_original_and_marks_reverted(tmp_path: Path) -> None:
    tools, journal, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "code.py"
    target.write_text("original\n", encoding="utf-8")
    proposed = _run(
        tools["propose_patch"],
        _ctx(),
        ProposePatchArgs(path="code.py", old_string="original", new_string="patched"),
    )
    assert proposed.value is not None
    change_id = proposed.value["change_id"]
    assert not _run(tools["apply_change"], _ctx(), ApplyChangeArgs(change_id=change_id)).is_error
    assert target.read_text(encoding="utf-8") == "patched\n"

    reverted = _run(tools["revert_change"], _ctx(), RevertChangeArgs(change_id=change_id))
    assert not reverted.is_error
    assert reverted.value is not None
    assert reverted.value["reverted"] is True
    assert reverted.value["removed"] is False
    assert target.read_text(encoding="utf-8") == "original\n"
    record = journal.get(change_id)
    assert record is not None and record.status == "reverted"

    repeated = _run(tools["revert_change"], _ctx(), RevertChangeArgs(change_id=change_id))
    assert repeated.is_error
    assert repeated.code == str(ErrorCode.TOOL_FAILED)
    assert "already been reverted" in repeated.content
    assert target.read_text(encoding="utf-8") == "original\n"


def test_revert_created_file_marks_record_reverted(tmp_path: Path) -> None:
    tools, journal, _ = _setup(tmp_path)
    created = _run(tools["write_file"], _ctx(), WriteFileArgs(path="new.txt", content="v1\n"))
    assert created.value is not None
    change_id = created.value["change_id"]
    target = tmp_path / "ws" / "new.txt"
    assert target.is_file()

    removed = _run(tools["revert_change"], _ctx(), RevertChangeArgs(change_id=change_id))
    assert not removed.is_error
    assert removed.value is not None and removed.value["removed"] is True
    assert not target.exists()
    record = journal.get(change_id)
    assert record is not None and record.status == "reverted"
    again = _run(tools["revert_change"], _ctx(), RevertChangeArgs(change_id=change_id))
    assert again.is_error and "already been reverted" in again.content


# —— 台账列表 / 会话级倒序撤销 ——


def test_list_records_filters_by_session_and_sorts_desc(tmp_path: Path) -> None:
    tools, journal, _ = _setup(tmp_path)
    first = _run(tools["write_file"], _ctx("s1"), WriteFileArgs(path="a.txt", content="a1\n"))
    second = _run(
        tools["edit_file"], _ctx("s1"), EditFileArgs(path="a.txt", old_string="a1", new_string="a2")
    )
    other = _run(tools["write_file"], _ctx("s2"), WriteFileArgs(path="b.txt", content="b1\n"))
    assert first.value is not None and second.value is not None and other.value is not None
    first_id = first.value["change_id"]
    second_id = second.value["change_id"]
    other_id = other.value["change_id"]
    assert isinstance(first_id, str) and isinstance(second_id, str) and isinstance(other_id, str)

    root = journal.root
    assert root is not None
    (root / "not-a-change").mkdir()
    (root / "chg_zzzzzzzzzzzz").mkdir()

    everything = journal.list_records()
    assert [record.id for record in everything] == [other_id, second_id, first_id]
    created = [record.created_at for record in everything]
    assert created == sorted(created, reverse=True)

    s1 = journal.list_records("s1")
    assert {record.id for record in s1} == {first_id, second_id}
    assert all(record.session_id == "s1" for record in s1)
    s2 = journal.list_records("s2")
    assert [record.id for record in s2] == [other_id]
    assert journal.list_records("s3") == []


def test_revert_session_changes_restores_two_edits_in_reverse(tmp_path: Path) -> None:
    tools, journal, workspace = _setup(tmp_path)
    target = tmp_path / "ws" / "note.txt"
    target.write_text("v0\n", encoding="utf-8")
    assert not _run(tools["read_file"], _ctx(), ReadFileArgs(path="note.txt")).is_error
    first = _run(
        tools["edit_file"], _ctx(), EditFileArgs(path="note.txt", old_string="v0", new_string="v1")
    )
    second = _run(
        tools["edit_file"], _ctx(), EditFileArgs(path="note.txt", old_string="v1", new_string="v2")
    )
    assert first.value is not None and second.value is not None
    first_id = str(first.value["change_id"])
    second_id = str(second.value["change_id"])
    # 同时挂一条待审阅提议：它未落盘，不应被会话级撤销碰掉。
    pending = _run(
        tools["propose_patch"],
        _ctx(),
        ProposePatchArgs(path="note.txt", old_string="v2", new_string="v3"),
    )
    assert pending.value is not None
    pending_id = str(pending.value["change_id"])

    result = asyncio.run(revert_session_changes(workspace, journal, "s1"))
    assert result["failed"] is None
    assert result["remaining"] == 0
    reverted = result["reverted"]
    assert isinstance(reverted, list)
    assert [entry["change_id"] for entry in reverted] == [second_id, first_id]
    assert target.read_text(encoding="utf-8") == "v0\n"
    for change_id in (first_id, second_id):
        record = journal.get(change_id)
        assert record is not None and record.status == "reverted"
    pending_record = journal.get(pending_id)
    assert pending_record is not None and pending_record.status == "pending"

    # 回滚动作自身登记的 revert_change 记录不算作可撤销项，再跑一次没有可撤销内容。
    again = asyncio.run(revert_session_changes(workspace, journal, "s1"))
    assert again == {"reverted": [], "failed": None, "remaining": 0}


def test_revert_session_changes_stops_at_first_failure(tmp_path: Path) -> None:
    tools, journal, workspace = _setup(tmp_path)
    (tmp_path / "ws" / "f1.txt").write_text("a0\n", encoding="utf-8")
    (tmp_path / "ws" / "f2.txt").write_text("b0\n", encoding="utf-8")
    _run(tools["read_file"], _ctx(), ReadFileArgs(path="f1.txt"))
    _run(tools["read_file"], _ctx(), ReadFileArgs(path="f2.txt"))
    older = _run(
        tools["edit_file"], _ctx(), EditFileArgs(path="f1.txt", old_string="a0", new_string="a1")
    )
    newer = _run(
        tools["edit_file"], _ctx(), EditFileArgs(path="f2.txt", old_string="b0", new_string="b1")
    )
    assert older.value is not None and newer.value is not None
    older_id = str(older.value["change_id"])
    newer_id = str(newer.value["change_id"])
    # 外部改了较早变更的文件：倒序撤销先成功还原 f2，再碰到 f1 的 FS_STALE_VERSION 停下。
    (tmp_path / "ws" / "f1.txt").write_text("manual\n", encoding="utf-8")

    result = asyncio.run(revert_session_changes(workspace, journal, "s1"))
    assert result["remaining"] == 1
    failed = result["failed"]
    assert isinstance(failed, dict)
    assert failed["change_id"] == older_id
    assert failed["code"] == str(ErrorCode.FS_STALE_VERSION)
    reverted = result["reverted"]
    assert isinstance(reverted, list) and len(reverted) == 1
    assert reverted[0]["change_id"] == newer_id
    assert (tmp_path / "ws" / "f2.txt").read_text(encoding="utf-8") == "b0\n"
    assert (tmp_path / "ws" / "f1.txt").read_text(encoding="utf-8") == "manual\n"
    older_record = journal.get(older_id)
    newer_record = journal.get(newer_id)
    assert older_record is not None and older_record.status == "applied"
    assert newer_record is not None and newer_record.status == "reverted"

    # force=True 时覆盖后续手工修改，继续把剩余变更全部撤销。
    forced = asyncio.run(revert_session_changes(workspace, journal, "s1", force=True))
    assert forced["failed"] is None and forced["remaining"] == 0
    assert (tmp_path / "ws" / "f1.txt").read_text(encoding="utf-8") == "a0\n"


# —— 安全与兼容 ——


def test_change_journal_root_inside_workspace_rejected_for_propose(tmp_path: Path) -> None:
    (tmp_path / "ws").mkdir()
    workspace = Workspace(tmp_path / "ws")
    journal = ChangeJournal(tmp_path / "ws" / "inside-changes", workspace=workspace)
    tools = {tool.name: tool for tool in build_change_tools(LocalExecution(workspace), journal)}
    (tmp_path / "ws" / "a.txt").write_text("x\n", encoding="utf-8")
    with pytest.raises(ExecError, match="outside the workspace"):
        _run(
            tools["propose_patch"],
            _ctx(),
            ProposePatchArgs(path="a.txt", old_string="x", new_string="y"),
        )
    assert (tmp_path / "ws" / "a.txt").read_text(encoding="utf-8") == "x\n"


def test_change_tools_unavailable_without_journal(tmp_path: Path) -> None:
    (tmp_path / "ws").mkdir()
    tools = {
        tool.name: tool
        for tool in build_change_tools(LocalExecution(Workspace(tmp_path / "ws")), None)
    }
    proposed = _run(
        tools["propose_patch"],
        _ctx(),
        ProposePatchArgs(path="a.txt", old_string="a", new_string="b"),
    )
    assert proposed.is_error and proposed.code == str(ErrorCode.TOOL_FAILED)
    assert "not configured" in proposed.content
    applied = _run(tools["apply_change"], _ctx(), ApplyChangeArgs(change_id="chg_000000000000"))
    assert applied.is_error and applied.code == str(ErrorCode.TOOL_FAILED)
    assert "not configured" in applied.content
    reverted = _run(tools["revert_change"], _ctx(), RevertChangeArgs(change_id="chg_000000000000"))
    assert reverted.is_error and "not configured" in reverted.content


def test_legacy_meta_without_status_defaults_to_applied(tmp_path: Path) -> None:
    tools, journal, _ = _setup(tmp_path)
    created = _run(tools["write_file"], _ctx(), WriteFileArgs(path="legacy.txt", content="v1\n"))
    assert created.value is not None
    change_id = str(created.value["change_id"])
    root = journal.root
    assert root is not None
    meta_path = root / change_id / "meta.json"
    payload = json.loads(meta_path.read_text(encoding="utf-8"))
    payload.pop("status")
    meta_path.write_text(json.dumps(payload), encoding="utf-8")

    record = journal.get(change_id)
    assert record is not None
    assert record.status == "applied"
    assert journal.list_records("s1")[0].status == "applied"


def test_change_id_traversal_never_touches_outside_files(tmp_path: Path) -> None:
    tools, _, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "note.txt"
    target.write_text("keep\n", encoding="utf-8")
    for tool_name, args in (
        ("revert_change", RevertChangeArgs(change_id="../../outside")),
        ("revert_change", RevertChangeArgs(change_id="chg_../../escape")),
    ):
        outcome = _run(tools[tool_name], _ctx(), args)
        assert outcome.is_error
        assert outcome.code == str(ErrorCode.TOOL_INVALID_ARGUMENTS)
    assert target.read_text(encoding="utf-8") == "keep\n"
