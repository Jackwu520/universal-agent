"""B1（UA-STABLE-01 / 07-01 + 07-02）文件写入安全回归测试。

覆盖：
- edit_file 超编辑上限拒绝，原文件字节完全不变，不产生截断写回与变更台账记录；
- 二进制签名 / NUL 字节 / 非法 UTF-8 文件拒绝文本写回（不得 errors="replace" 回写）；
- 编辑保留 UTF-8 BOM、CRLF 与原有文件权限；
- 外部并发修改时观察守卫仍拒绝覆盖；
- 写入/替换失败原文件完整，且不产生虚假变更或撤销记录；
- kernel 共享原子字节写原语的权限保留与异常清理；
- apply / revert / 删除路径落盘失败不产生虚假记录。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

from universal_agent.kernel.errors import ErrorCode
from universal_agent.tool.definitions.changes import build_change_tools
from universal_agent.tool.definitions.edit_guard import ReadObservation
from universal_agent.tool.definitions.files import (
    EditFileArgs,
    ReadFileArgs,
    WriteFileArgs,
    build_file_tools,
)
from universal_agent.tool.execution.changes import (
    APPLIED,
    PENDING,
    ChangeError,
    ChangeJournal,
    apply_pending,
    revert_record,
)
from universal_agent.tool.execution.local import LocalExecution, Workspace
from universal_agent.tool.types import ToolContext, ToolDefinition, ToolOutcome

MAX_EDIT_BYTES = 4_000_000


def _ctx(session: str = "s1") -> ToolContext:
    return ToolContext(session_id=session, turn=1, step=1)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _setup(
    tmp_path: Path,
) -> tuple[dict[str, ToolDefinition], ChangeJournal, LocalExecution, Workspace]:
    workspace_root = tmp_path / "ws"
    workspace_root.mkdir(parents=True, exist_ok=True)
    workspace = Workspace(workspace_root)
    execution = LocalExecution(workspace)
    observation = ReadObservation()
    journal = ChangeJournal(tmp_path / "changes", workspace=workspace)
    definitions = [
        *build_file_tools(execution, observation=observation, changes=journal),
        *build_change_tools(execution, journal, observation=observation),
    ]
    return {tool.name: tool for tool in definitions}, journal, execution, workspace


def _run(tool: ToolDefinition, ctx: ToolContext, args: object) -> ToolOutcome:
    return asyncio.run(tool.handler(ctx, args))


# —— 大文件上限 ——


def test_edit_rejects_file_over_edit_limit_and_leaves_bytes_untouched(tmp_path: Path) -> None:
    tools, journal, _, _ = _setup(tmp_path)
    raw = b"alpha\n" + b"x" * (MAX_EDIT_BYTES + 1 - 6)
    assert len(raw) == MAX_EDIT_BYTES + 1
    target = tmp_path / "ws" / "big.txt"
    target.write_bytes(raw)
    read = _run(tools["read_file"], _ctx(), ReadFileArgs(path="big.txt"))
    assert not read.is_error

    outcome = _run(
        tools["edit_file"],
        _ctx(),
        EditFileArgs(path="big.txt", old_string="alpha", new_string="omega"),
    )
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert "too large" in outcome.content and "limit" in outcome.content
    assert target.read_bytes() == raw
    assert journal.list_records() == []
    assert sorted(p.name for p in target.parent.iterdir()) == ["big.txt"]


def test_edit_accepts_file_at_edit_limit_boundary(tmp_path: Path) -> None:
    tools, journal, _, _ = _setup(tmp_path)
    body = b"alpha\n" + b"x" * (MAX_EDIT_BYTES - 6)
    assert len(body) == MAX_EDIT_BYTES
    target = tmp_path / "ws" / "edge.txt"
    target.write_bytes(body)
    read = _run(tools["read_file"], _ctx(), ReadFileArgs(path="edge.txt"))
    assert not read.is_error

    outcome = _run(
        tools["edit_file"],
        _ctx(),
        EditFileArgs(path="edge.txt", old_string="alpha", new_string="omega"),
    )
    assert not outcome.is_error, outcome.content
    assert target.read_bytes() == b"omega\n" + b"x" * (MAX_EDIT_BYTES - 6)
    assert len(journal.list_records()) == 1
    assert sorted(p.name for p in target.parent.iterdir()) == ["edge.txt"]


# —— 二进制 / 无法无损解码 ——


def test_edit_rejects_invalid_utf8_instead_of_replacement_write(tmp_path: Path) -> None:
    tools, journal, _, _ = _setup(tmp_path)
    raw = b"alpha\n" + b"ok\n" * 30 + b"\xff\xfe\n"
    target = tmp_path / "ws" / "legacy.txt"
    target.write_bytes(raw)
    _run(tools["read_file"], _ctx(), ReadFileArgs(path="legacy.txt"))

    outcome = _run(
        tools["edit_file"],
        _ctx(),
        EditFileArgs(path="legacy.txt", old_string="alpha", new_string="omega"),
    )
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert "UTF-8" in outcome.content
    assert target.read_bytes() == raw
    assert journal.list_records() == []
    assert sorted(p.name for p in target.parent.iterdir()) == ["legacy.txt"]


def test_edit_rejects_binary_signature_file(tmp_path: Path) -> None:
    tools, journal, _, _ = _setup(tmp_path)
    raw = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24 + b"hello text\n"
    target = tmp_path / "ws" / "pic.png"
    target.write_bytes(raw)
    _run(tools["read_file"], _ctx(), ReadFileArgs(path="pic.png"))

    outcome = _run(
        tools["edit_file"],
        _ctx(),
        EditFileArgs(path="pic.png", old_string="hello", new_string="world"),
    )
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert "not editable text" in outcome.content
    assert target.read_bytes() == raw
    assert journal.list_records() == []


def test_edit_rejects_nul_bytes_binary(tmp_path: Path) -> None:
    tools, journal, _, _ = _setup(tmp_path)
    raw = b"alpha\x00beta\n"
    target = tmp_path / "ws" / "blob.dat"
    target.write_bytes(raw)
    _run(tools["read_file"], _ctx(), ReadFileArgs(path="blob.dat"))

    outcome = _run(
        tools["edit_file"],
        _ctx(),
        EditFileArgs(path="blob.dat", old_string="alpha", new_string="omega"),
    )
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert "NUL" in outcome.content
    assert target.read_bytes() == raw
    assert journal.list_records() == []


# —— BOM / CRLF / 权限 ——


def test_edit_preserves_utf8_bom_and_crlf(tmp_path: Path) -> None:
    tools, _, _, _ = _setup(tmp_path)
    raw = "\ufeffline1\r\nline2\r\nline3\r\n".encode()
    target = tmp_path / "ws" / "win.txt"
    target.write_bytes(raw)
    _run(tools["read_file"], _ctx(), ReadFileArgs(path="win.txt"))

    outcome = _run(
        tools["edit_file"],
        _ctx(),
        EditFileArgs(path="win.txt", old_string="line2", new_string="line two"),
    )
    assert not outcome.is_error, outcome.content
    assert target.read_bytes() == "\ufeffline1\r\nline two\r\nline3\r\n".encode()
    assert sorted(p.name for p in target.parent.iterdir()) == ["win.txt"]


def test_edit_preserves_existing_file_permissions(tmp_path: Path) -> None:
    tools, _, _, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "perm.txt"
    target.write_bytes(b"alpha\n")
    if os.name != "nt":
        os.chmod(target, 0o640)
    mode_before = stat.S_IMODE(target.stat().st_mode)
    _run(tools["read_file"], _ctx(), ReadFileArgs(path="perm.txt"))

    outcome = _run(
        tools["edit_file"],
        _ctx(),
        EditFileArgs(path="perm.txt", old_string="alpha", new_string="beta"),
    )
    assert not outcome.is_error, outcome.content
    assert stat.S_IMODE(target.stat().st_mode) == mode_before
    assert target.read_bytes() == b"beta\n"
    assert sorted(p.name for p in target.parent.iterdir()) == ["perm.txt"]


# —— 并发修改 / 写入失败 ——


def test_write_file_rejects_overwrite_after_external_modification(tmp_path: Path) -> None:
    tools, journal, _, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "a.txt"
    target.write_bytes(b"v1\n")
    _run(tools["read_file"], _ctx(), ReadFileArgs(path="a.txt"))
    target.write_bytes(b"user edit\n")

    outcome = _run(tools["write_file"], _ctx(), WriteFileArgs(path="a.txt", content="agent\n"))
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.FS_STALE_VERSION)
    assert target.read_bytes() == b"user edit\n"
    assert journal.list_records() == []


def test_edit_write_failure_leaves_original_and_no_change_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools, journal, _, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "a.txt"
    raw = b"alpha\n"
    target.write_bytes(raw)
    _run(tools["read_file"], _ctx(), ReadFileArgs(path="a.txt"))

    async def fail_write_text(self: LocalExecution, path: str, text: str) -> int:
        raise OSError("simulated disk failure")

    monkeypatch.setattr(LocalExecution, "write_text", fail_write_text)
    outcome = _run(
        tools["edit_file"],
        _ctx(),
        EditFileArgs(path="a.txt", old_string="alpha", new_string="beta"),
    )
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert "failed to write" in outcome.content
    assert target.read_bytes() == raw
    assert journal.list_records() == []
    assert sorted(p.name for p in target.parent.iterdir()) == ["a.txt"]


def test_write_file_failure_leaves_original_and_no_change_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools, journal, _, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "a.txt"
    raw = b"keep\n"
    target.write_bytes(raw)
    _run(tools["read_file"], _ctx(), ReadFileArgs(path="a.txt"))

    async def fail_write_text(self: LocalExecution, path: str, text: str) -> int:
        raise OSError("simulated disk failure")

    monkeypatch.setattr(LocalExecution, "write_text", fail_write_text)
    outcome = _run(tools["write_file"], _ctx(), WriteFileArgs(path="a.txt", content="new\n"))
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert target.read_bytes() == raw
    assert journal.list_records() == []


def test_edit_replace_failure_leaves_original_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools, journal, _, _ = _setup(tmp_path)
    target = tmp_path / "ws" / "a.txt"
    raw = b"alpha\n"
    target.write_bytes(raw)
    _run(tools["read_file"], _ctx(), ReadFileArgs(path="a.txt"))

    from universal_agent.kernel import fs as kernel_fs

    def always_locked(src: object, dst: object) -> None:
        raise PermissionError("target locked")

    monkeypatch.setattr(kernel_fs.os, "replace", always_locked)
    outcome = _run(
        tools["edit_file"],
        _ctx(),
        EditFileArgs(path="a.txt", old_string="alpha", new_string="beta"),
    )
    assert outcome.is_error
    assert outcome.code == str(ErrorCode.TOOL_FAILED)
    assert target.read_bytes() == raw
    assert journal.list_records() == []
    assert sorted(p.name for p in target.parent.iterdir()) == ["a.txt"]


# —— kernel 原子字节写原语 ——


def test_atomic_write_bytes_replaces_and_preserves_permissions(tmp_path: Path) -> None:
    from universal_agent.kernel.fs import atomic_write_bytes

    target = tmp_path / "data.bin"
    target.write_bytes(b"old")
    if os.name != "nt":
        os.chmod(target, 0o640)
    mode_before = stat.S_IMODE(target.stat().st_mode)
    atomic_write_bytes(target, b"new-\x00\xff")
    assert target.read_bytes() == b"new-\x00\xff"
    assert stat.S_IMODE(target.stat().st_mode) == mode_before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["data.bin"]

    nested = tmp_path / "a" / "b" / "c.bin"
    atomic_write_bytes(nested, b"nested")
    assert nested.read_bytes() == b"nested"
    assert sorted(p.name for p in nested.parent.iterdir()) == ["c.bin"]


def test_atomic_write_bytes_cleans_tmp_when_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from universal_agent.kernel import fs as kernel_fs

    target = tmp_path / "data.bin"
    target.write_bytes(b"old")

    def always_locked(src: object, dst: object) -> None:
        raise PermissionError("locked by another process")

    monkeypatch.setattr(kernel_fs.os, "replace", always_locked)
    with pytest.raises(PermissionError):
        kernel_fs.atomic_write_bytes(target, b"new")
    assert target.read_bytes() == b"old"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["data.bin"]


def test_atomic_write_bytes_cleans_tmp_when_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from universal_agent.kernel import fs as kernel_fs

    target = tmp_path / "data.bin"
    target.write_bytes(b"old")

    def fail_write_bytes(self: Path, data: bytes) -> int:
        raise OSError("simulated disk full")

    monkeypatch.setattr(Path, "write_bytes", fail_write_bytes)
    with pytest.raises(OSError):
        kernel_fs.atomic_write_bytes(target, b"new")
    assert target.read_bytes() == b"old"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["data.bin"]


def test_atomic_write_text_still_roundtrips_utf8(tmp_path: Path) -> None:
    from universal_agent.kernel.fs import atomic_write_text

    target = tmp_path / "sub" / "note.json"
    atomic_write_text(target, '{"中文": 1}\n')
    assert json.loads(target.read_text(encoding="utf-8")) == {"中文": 1}
    assert sorted(p.name for p in target.parent.iterdir()) == ["note.json"]


# —— 变更台账 apply / revert 写入失败 ——


def test_apply_pending_write_failure_keeps_file_and_pending_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace_root = tmp_path / "ws"
    workspace_root.mkdir()
    workspace = Workspace(workspace_root)
    journal = ChangeJournal(tmp_path / "changes", workspace=workspace)
    target = workspace_root / "note.txt"
    target.write_bytes(b"v1\n")
    before, after = b"v1\n", b"v2\n"
    record = journal.record_pending(
        path="note.txt",
        existed=True,
        before=before,
        after=after,
        sha_before=_sha(before),
        sha_after=_sha(after),
        tool="propose_patch",
        session_id="s1",
    )

    def fail_write_bytes(self: Path, data: bytes) -> int:
        raise OSError("simulated disk full")

    monkeypatch.setattr(Path, "write_bytes", fail_write_bytes)
    with pytest.raises(ChangeError) as excinfo:
        asyncio.run(apply_pending(workspace, journal, record, session_id="s1"))
    assert excinfo.value.code == str(ErrorCode.TOOL_FAILED)
    assert target.read_bytes() == before
    assert sorted(p.name for p in workspace_root.iterdir()) == ["note.txt"]
    monkeypatch.undo()
    stored = journal.get(record.id)
    assert stored is not None and stored.status == PENDING
    assert [r.id for r in journal.list_records()] == [record.id]


def test_revert_record_write_failure_keeps_file_and_no_bogus_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace_root = tmp_path / "ws"
    workspace_root.mkdir()
    workspace = Workspace(workspace_root)
    journal = ChangeJournal(tmp_path / "changes", workspace=workspace)
    target = workspace_root / "note.txt"
    target.write_bytes(b"v1\n")
    before, after = b"v1\n", b"v2\n"
    record = journal.record(
        path="note.txt",
        existed=True,
        before=before,
        sha_before=_sha(before),
        sha_after=_sha(after),
        tool="edit_file",
        session_id="s1",
        after_size=len(after),
    )
    target.write_bytes(after)

    def fail_write_bytes(self: Path, data: bytes) -> int:
        raise OSError("simulated disk full")

    monkeypatch.setattr(Path, "write_bytes", fail_write_bytes)
    with pytest.raises(ChangeError) as excinfo:
        asyncio.run(revert_record(workspace, journal, record, session_id="s1"))
    assert excinfo.value.code == str(ErrorCode.TOOL_FAILED)
    assert target.read_bytes() == after
    assert sorted(p.name for p in workspace_root.iterdir()) == ["note.txt"]
    monkeypatch.undo()
    stored = journal.get(record.id)
    assert stored is not None and stored.status == APPLIED
    assert [r.id for r in journal.list_records()] == [record.id]


def test_revert_new_file_unlink_failure_keeps_file_and_no_bogus_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace_root = tmp_path / "ws"
    workspace_root.mkdir()
    workspace = Workspace(workspace_root)
    journal = ChangeJournal(tmp_path / "changes", workspace=workspace)
    target = workspace_root / "new.txt"
    target.write_bytes(b"data\n")
    record = journal.record(
        path="new.txt",
        existed=False,
        before=None,
        sha_before=None,
        sha_after=_sha(b"data\n"),
        tool="write_file",
        session_id="s1",
        after_size=5,
    )
    original_unlink = Path.unlink

    def fail_unlink(self: Path, *args: object, **kwargs: object) -> None:
        if self == target:
            raise OSError("simulated unlink failure")
        original_unlink(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "unlink", fail_unlink)
    with pytest.raises(ChangeError) as excinfo:
        asyncio.run(revert_record(workspace, journal, record, session_id="s1"))
    assert excinfo.value.code == str(ErrorCode.TOOL_FAILED)
    assert target.exists() and target.read_bytes() == b"data\n"
    monkeypatch.undo()
    stored = journal.get(record.id)
    assert stored is not None and stored.status == APPLIED
    assert [r.id for r in journal.list_records()] == [record.id]
