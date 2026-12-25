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
import contextlib
import hashlib
import json
import os
import stat
import threading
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

    async def fail_write_text(
        self: LocalExecution,
        path: str,
        text: str,
        *,
        expected_sha256: str | None = None,
        expect_absent: bool = False,
    ) -> int:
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

    async def fail_write_text(
        self: LocalExecution,
        path: str,
        text: str,
        *,
        expected_sha256: str | None = None,
        expect_absent: bool = False,
    ) -> int:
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


# —— 独立复核返工 R2（07-01 / 07-02）——


def test_cancel_during_write_file_keeps_disk_and_ledger_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """写入线程被取消时不得留下"文件已替换但台账/已读记录未更新"的不一致。"""
    from universal_agent.kernel import fs as kernel_fs

    tools, journal, _, workspace = _setup(tmp_path)
    ctx = _ctx()
    target = workspace.root / "note.txt"
    target.write_text("original\n", encoding="utf-8")
    read = _run(tools["read_file"], ctx, ReadFileArgs(path="note.txt"))
    assert not read.is_error

    started = threading.Event()
    release = threading.Event()
    replaced = threading.Event()
    real_write_bytes = Path.write_bytes

    def blocking_write_bytes(self: Path, data: bytes) -> int:
        if ".tmp." in self.name:
            started.set()
            assert release.wait(5)
        return real_write_bytes(self, data)

    real_replace_retry = kernel_fs._replace_with_retry

    def tracking_replace(tmp: Path, path: Path) -> None:
        real_replace_retry(tmp, path)
        replaced.set()

    monkeypatch.setattr(Path, "write_bytes", blocking_write_bytes)
    monkeypatch.setattr(kernel_fs, "_replace_with_retry", tracking_replace)

    async def scenario() -> None:
        task = asyncio.create_task(
            tools["write_file"].handler(
                ctx, WriteFileArgs(path="note.txt", content="overwritten\n")
            )
        )
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        # 修前实现的后台线程可能在任务取消后仍完成替换：等它落定再断言，避免竞态。
        await asyncio.to_thread(replaced.wait, 0.5)

    asyncio.run(scenario())
    monkeypatch.undo()

    assert target.read_text(encoding="utf-8") == "original\n"
    assert journal.list_records(ctx.session_id) == []
    assert sorted(p.name for p in workspace.root.iterdir()) == ["note.txt"]
    # 取消后已读记录未被破坏：无需重读即可正常写入并登记一条台账。
    outcome = _run(
        tools["write_file"], ctx, WriteFileArgs(path="note.txt", content="after cancel\n")
    )
    assert not outcome.is_error, outcome.content
    assert target.read_text(encoding="utf-8") == "after cancel\n"
    assert len(journal.list_records(ctx.session_id)) == 1


def test_cancel_during_apply_pending_keeps_disk_and_status_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from universal_agent.kernel import fs as kernel_fs

    workspace_root = tmp_path / "ws"
    workspace_root.mkdir()
    workspace = Workspace(workspace_root)
    journal = ChangeJournal(tmp_path / "changes", workspace=workspace)
    target = workspace_root / "note.txt"
    target.write_bytes(b"v1\n")
    record = journal.record_pending(
        path="note.txt",
        existed=True,
        before=b"v1\n",
        after=b"v2\n",
        sha_before=_sha(b"v1\n"),
        sha_after=_sha(b"v2\n"),
        tool="propose_patch",
        session_id="s1",
    )
    started = threading.Event()
    release = threading.Event()
    replaced = threading.Event()
    real_write_bytes = Path.write_bytes

    def blocking_write_bytes(self: Path, data: bytes) -> int:
        if ".tmp." in self.name:
            started.set()
            assert release.wait(5)
        return real_write_bytes(self, data)

    real_replace_retry = kernel_fs._replace_with_retry

    def tracking_replace(tmp: Path, path: Path) -> None:
        real_replace_retry(tmp, path)
        replaced.set()

    monkeypatch.setattr(Path, "write_bytes", blocking_write_bytes)
    monkeypatch.setattr(kernel_fs, "_replace_with_retry", tracking_replace)

    async def scenario() -> None:
        task = asyncio.create_task(apply_pending(workspace, journal, record, session_id="s1"))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.to_thread(replaced.wait, 0.5)

    asyncio.run(scenario())
    monkeypatch.undo()

    assert target.read_bytes() == b"v1\n"
    stored = journal.get(record.id)
    assert stored is not None and stored.status == PENDING
    assert [r.id for r in journal.list_records()] == [record.id]
    assert sorted(p.name for p in workspace_root.iterdir()) == ["note.txt"]


def test_cancel_during_revert_restore_keeps_disk_status_and_records_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from universal_agent.kernel import fs as kernel_fs

    workspace_root = tmp_path / "ws"
    workspace_root.mkdir()
    workspace = Workspace(workspace_root)
    journal = ChangeJournal(tmp_path / "changes", workspace=workspace)
    target = workspace_root / "note.txt"
    target.write_bytes(b"v1\n")
    record = journal.record(
        path="note.txt",
        existed=True,
        before=b"v1\n",
        sha_before=_sha(b"v1\n"),
        sha_after=_sha(b"v2\n"),
        tool="edit_file",
        session_id="s1",
        after_size=3,
    )
    target.write_bytes(b"v2\n")
    started = threading.Event()
    release = threading.Event()
    replaced = threading.Event()
    real_write_bytes = Path.write_bytes

    def blocking_write_bytes(self: Path, data: bytes) -> int:
        if ".tmp." in self.name:
            started.set()
            assert release.wait(5)
        return real_write_bytes(self, data)

    real_replace_retry = kernel_fs._replace_with_retry

    def tracking_replace(tmp: Path, path: Path) -> None:
        real_replace_retry(tmp, path)
        replaced.set()

    monkeypatch.setattr(Path, "write_bytes", blocking_write_bytes)
    monkeypatch.setattr(kernel_fs, "_replace_with_retry", tracking_replace)

    async def scenario() -> None:
        task = asyncio.create_task(revert_record(workspace, journal, record, session_id="s1"))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.to_thread(replaced.wait, 0.5)

    asyncio.run(scenario())
    monkeypatch.undo()

    assert target.read_bytes() == b"v2\n"
    stored = journal.get(record.id)
    assert stored is not None and stored.status == APPLIED
    assert [r.id for r in journal.list_records()] == [record.id]
    assert sorted(p.name for p in workspace_root.iterdir()) == ["note.txt"]


def test_atomic_write_bytes_cleans_readonly_tmp_after_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows 语义：目标只读导致替换失败后，只读临时副本也必须能删掉。"""
    from universal_agent.kernel import fs as kernel_fs

    target = tmp_path / "readonly.bin"
    target.write_bytes(b"old")
    os.chmod(target, stat.S_IRUSR)
    real_unlink = os.unlink

    def windows_like_unlink(path: object, *args: object, **kwargs: object) -> None:
        mode = 0
        with contextlib.suppress(OSError):
            mode = stat.S_IMODE(os.stat(path).st_mode)
        if os.path.isfile(path) and not (mode & stat.S_IWUSR):
            raise PermissionError(f"readonly file cannot be removed: {path}")
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    def always_locked(src: object, dst: object) -> None:
        raise PermissionError("readonly target locked")

    monkeypatch.setattr(kernel_fs.os, "replace", always_locked)
    monkeypatch.setattr(kernel_fs.os, "unlink", windows_like_unlink)
    try:
        with pytest.raises(PermissionError):
            kernel_fs.atomic_write_bytes(target, b"new")
        leftovers = sorted(p.name for p in tmp_path.iterdir())
        assert leftovers == ["readonly.bin"], leftovers
        assert target.read_bytes() == b"old"
    finally:
        monkeypatch.undo()
        for item in tmp_path.iterdir():
            with contextlib.suppress(OSError):
                os.chmod(item, stat.S_IRUSR | stat.S_IWUSR)


def test_atomic_write_creates_tmp_with_private_permissions_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """临时文件必须在写入任何内容之前就以 0o600 创建。"""
    from universal_agent.kernel import fs as kernel_fs

    target = tmp_path / "secret.txt"
    real_open = os.open
    opened: list[tuple[str, int, int]] = []

    def tracking_open(
        path: object, flags: int, mode: int = 0o777, *args: object, **kw: object
    ) -> int:
        opened.append((str(path), flags, mode))
        return real_open(path, flags, mode, *args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(kernel_fs.os, "open", tracking_open)
    kernel_fs.atomic_write_bytes(target, b"secret-bytes")
    monkeypatch.undo()

    tmp_calls = [item for item in opened if ".tmp." in item[0]]
    assert tmp_calls, "temporary file must be created explicitly with restricted mode"
    _, flags, mode = tmp_calls[0]
    assert flags & os.O_CREAT
    assert mode == 0o600
    assert target.read_bytes() == b"secret-bytes"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["secret.txt"]


def test_write_file_rejects_change_between_guard_and_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools, journal, _, workspace = _setup(tmp_path)
    ctx = _ctx()
    target = workspace.root / "a.txt"
    target.write_bytes(b"v1\n")
    _run(tools["read_file"], ctx, ReadFileArgs(path="a.txt"))
    armed = {"on": False}
    real_write_bytes = Path.write_bytes

    def racing_write_bytes(self: Path, data: bytes) -> int:
        result = real_write_bytes(self, data)
        if armed["on"] and ".tmp." in self.name:
            real_write_bytes(target, b"concurrent edit\n")
        return result

    monkeypatch.setattr(Path, "write_bytes", racing_write_bytes)
    armed["on"] = True
    outcome = _run(tools["write_file"], ctx, WriteFileArgs(path="a.txt", content="agent\n"))
    armed["on"] = False
    monkeypatch.undo()

    assert outcome.is_error
    assert outcome.code == str(ErrorCode.FS_STALE_VERSION)
    assert target.read_bytes() == b"concurrent edit\n"
    assert journal.list_records() == []
    assert sorted(p.name for p in workspace.root.iterdir()) == ["a.txt"]


def test_edit_file_rejects_change_between_read_and_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools, journal, _, workspace = _setup(tmp_path)
    ctx = _ctx()
    target = workspace.root / "a.txt"
    target.write_bytes(b"alpha\n")
    _run(tools["read_file"], ctx, ReadFileArgs(path="a.txt"))
    armed = {"on": False}
    real_write_bytes = Path.write_bytes

    def racing_write_bytes(self: Path, data: bytes) -> int:
        result = real_write_bytes(self, data)
        if armed["on"] and ".tmp." in self.name:
            real_write_bytes(target, b"concurrent edit\n")
        return result

    monkeypatch.setattr(Path, "write_bytes", racing_write_bytes)
    armed["on"] = True
    outcome = _run(
        tools["edit_file"],
        ctx,
        EditFileArgs(path="a.txt", old_string="alpha", new_string="omega"),
    )
    armed["on"] = False
    monkeypatch.undo()

    assert outcome.is_error
    assert outcome.code == str(ErrorCode.FS_STALE_VERSION)
    assert target.read_bytes() == b"concurrent edit\n"
    assert journal.list_records() == []
    assert sorted(p.name for p in workspace.root.iterdir()) == ["a.txt"]


def test_apply_pending_rejects_change_between_check_and_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace_root = tmp_path / "ws"
    workspace_root.mkdir()
    workspace = Workspace(workspace_root)
    journal = ChangeJournal(tmp_path / "changes", workspace=workspace)
    target = workspace_root / "note.txt"
    target.write_bytes(b"v1\n")
    record = journal.record_pending(
        path="note.txt",
        existed=True,
        before=b"v1\n",
        after=b"v2\n",
        sha_before=_sha(b"v1\n"),
        sha_after=_sha(b"v2\n"),
        tool="propose_patch",
        session_id="s1",
    )
    real_write_bytes = Path.write_bytes

    def racing_write_bytes(self: Path, data: bytes) -> int:
        result = real_write_bytes(self, data)
        if ".tmp." in self.name:
            real_write_bytes(target, b"concurrent\n")
        return result

    monkeypatch.setattr(Path, "write_bytes", racing_write_bytes)
    with pytest.raises(ChangeError) as excinfo:
        asyncio.run(apply_pending(workspace, journal, record, session_id="s1"))
    monkeypatch.undo()

    assert excinfo.value.code == str(ErrorCode.FS_STALE_VERSION)
    assert target.read_bytes() == b"concurrent\n"
    stored = journal.get(record.id)
    assert stored is not None and stored.status == PENDING
    assert [r.id for r in journal.list_records()] == [record.id]
    assert sorted(p.name for p in workspace_root.iterdir()) == ["note.txt"]
