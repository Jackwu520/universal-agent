"""17 处独立 tmp+replace 原子写收敛到 kernel/fs.py 后的关键语义固化。

覆盖：私有 0600 临时文件、目标权限保持/强制 0600、失败清理且不破坏旧目标、
异常文案与错误码、以及不残留 .tmp 文件。
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from universal_agent.attachment.store import ChatAttachmentStore
from universal_agent.config.settings import update_env_file
from universal_agent.interfaces.api.server import control_file, write_control
from universal_agent.kernel.errors import ConfigError
from universal_agent.kernel.fs import atomic_write_bytes, atomic_write_text
from universal_agent.model.catalog import ModelCatalog
from universal_agent.security.env_store import ENV_STORE_FILE_NAME, EnvVarStore
from universal_agent.session import store as session_store
from universal_agent.tool.execution.changes import ChangeJournal
from universal_agent.tool.execution.local import Workspace

_POSIX = os.name == "posix"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _leftovers(directory: Path) -> list[str]:
    return sorted(
        p.name for p in directory.iterdir() if ".tmp." in p.name or p.name.endswith(".tmp")
    )


def _block_replace(monkeypatch: pytest.MonkeyPatch) -> None:
    real_replace = os.replace

    def fail_replace(src: object, dst: object) -> None:
        if ".tmp." in Path(str(src)).name:
            raise PermissionError("simulated replace contention")
        real_replace(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", fail_replace)


def test_update_env_file_atomic_and_cleans_tmp(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("# 决策记录\nA=1\nB=2\n", encoding="utf-8")
    update_env_file(env, {"A": "9", "C": "3"})
    assert env.read_text(encoding="utf-8") == "# 决策记录\nA=9\nB=2\nC=3\n"
    assert _leftovers(tmp_path) == []
    if _POSIX:
        assert _mode(env) == 0o600


def test_update_env_file_preserves_original_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / ".env"
    env.write_text("# 决策记录\nA=1\n", encoding="utf-8")
    _block_replace(monkeypatch)
    with pytest.raises(PermissionError):
        update_env_file(env, {"A": "9"})
    assert env.read_text(encoding="utf-8") == "# 决策记录\nA=1\n"
    assert _leftovers(tmp_path) == []


def test_write_control_forces_private_mode_and_cleans_tmp(tmp_path: Path) -> None:
    path = control_file(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("stale", encoding="utf-8")
    if _POSIX:
        path.chmod(0o644)
    write_control(tmp_path, port=18080, token="secret-token", pid=4321)
    info = json.loads(path.read_text(encoding="utf-8"))
    assert (info["port"], info["token"], info["pid"]) == (18080, "secret-token", 4321)
    assert _leftovers(tmp_path) == []
    if _POSIX:
        assert _mode(path) == 0o600


def test_env_store_forces_private_mode_on_existing_wider_target(tmp_path: Path) -> None:
    path = tmp_path / ENV_STORE_FILE_NAME
    path.write_text('{"version": 1, "variables": {}}', encoding="utf-8")
    if _POSIX:
        path.chmod(0o644)
    store = EnvVarStore(tmp_path)
    store.create("API_KEY", "desc")
    assert store.get_value("API_KEY") is None
    assert _leftovers(tmp_path) == []
    if _POSIX:
        assert _mode(path) == 0o600


def test_model_catalog_save_wraps_oserror_and_cleans_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "models.json"
    target.write_text('{"version": 1}', encoding="utf-8")
    _block_replace(monkeypatch)
    with pytest.raises(ConfigError, match="cannot write model catalog:"):
        ModelCatalog().save(target)
    assert target.read_text(encoding="utf-8") == '{"version": 1}'
    assert _leftovers(tmp_path) == []


def test_change_journal_meta_uses_private_tmp_and_cleans_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "ws").mkdir()
    workspace = Workspace(tmp_path / "ws")
    journal = ChangeJournal(tmp_path / "changes", workspace=workspace)
    folder = journal.ensure_root() / "chg_test"
    folder.mkdir()
    from universal_agent.tool.execution.changes import ChangeRecord

    record = ChangeRecord(
        id="chg_test",
        path="a.txt",
        existed=False,
        backup=False,
        sha_before=None,
        sha_after=None,
        tool="write_file",
        session_id="s1",
        created_at="2026-12-25T00:00:00+00:00",
        bytes_before=0,
        bytes_after=0,
    )
    journal._write_meta(folder, record)
    meta_path = folder / "meta.json"
    assert json.loads(meta_path.read_text(encoding="utf-8"))["id"] == "chg_test"
    assert _leftovers(folder) == []
    if _POSIX:
        assert _mode(meta_path) == 0o600

    _block_replace(monkeypatch)
    with pytest.raises(PermissionError):
        journal._write_meta(folder, replace(record, tool="edit_file"))
    assert json.loads(meta_path.read_text(encoding="utf-8"))["tool"] == "write_file"
    assert _leftovers(folder) == []


def test_content_addressed_write_uses_private_tmp_and_cleans_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-12：BlobStore 已删除；其底层语义（sha256 内容寻址 + 原子写原语）继续固化。"""
    assert "BlobStore" not in session_store.__all__
    assert not hasattr(session_store, "BlobStore")

    root = tmp_path / "blobs"
    root.mkdir()
    data = b"blob-bytes"
    target = root / hashlib.sha256(data).hexdigest()
    atomic_write_bytes(target, data)
    assert target.read_bytes() == data
    assert _leftovers(root) == []
    if _POSIX:
        assert _mode(target) == 0o600

    real_write_bytes = Path.write_bytes
    tmp_modes: list[int] = []

    def tracking_write_bytes(self: Path, data: bytes) -> int:
        result = real_write_bytes(self, data)
        if ".tmp." in self.name:
            tmp_modes.append(_mode(self))
            raise OSError("simulated tmp write failure")
        return result

    monkeypatch.setattr(Path, "write_bytes", tracking_write_bytes)
    other = root / hashlib.sha256(b"other-bytes").hexdigest()
    with pytest.raises(OSError, match="simulated tmp write failure"):
        atomic_write_bytes(other, b"other-bytes")
    monkeypatch.undo()
    assert tmp_modes == ([0o600] if _POSIX else tmp_modes)
    assert not other.exists()
    assert _leftovers(root) == []


def test_attachment_writes_leave_no_tmp(tmp_path: Path) -> None:
    store = ChatAttachmentStore(tmp_path / "att", tmp_path)
    stored = store.save(b"hello world", "note.txt", "text/plain")
    assert (tmp_path / stored.workspace_path).read_bytes() == b"hello world"
    assert _leftovers(store.root) == []
    if _POSIX:
        assert all(_mode(p) == 0o600 for p in store.root.iterdir())


def test_atomic_write_text_is_the_single_text_sink(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "data.json"
    atomic_write_text(target, '{"中文": 1}\n')
    assert target.read_text(encoding="utf-8") == '{"中文": 1}\n'
    assert _leftovers(tmp_path / "sub") == []


# ——— S-04：剩余 7 处状态文件直写收敛（含写入中断/替换失败时旧文件不被破坏）


def test_workspace_choice_persist_is_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """application._persist_workspace_choice：替换失败只降级，旧选择文件仍完整。"""
    from types import SimpleNamespace

    from universal_agent.bootstrap.application import Runtime

    state = tmp_path / ".ua" / "workspace.json"
    state.parent.mkdir(parents=True)
    state.write_text('{"workspace": "old"}', encoding="utf-8")
    candidate = tmp_path / "next"
    fake: Any = SimpleNamespace(_workspace_state_path=state)

    _block_replace(monkeypatch)
    Runtime._persist_workspace_choice(fake, candidate)  # 写失败只记日志，不抛
    monkeypatch.undo()
    assert json.loads(state.read_text(encoding="utf-8")) == {"workspace": "old"}
    assert _leftovers(state.parent) == []

    Runtime._persist_workspace_choice(fake, candidate)
    assert json.loads(state.read_text(encoding="utf-8")) == {"workspace": str(candidate)}
    assert _leftovers(state.parent) == []


def test_world_state_save_is_atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """application._save_world_state：替换失败只降级，旧 worlds.json 仍完整。"""
    from types import SimpleNamespace

    from universal_agent.bootstrap.application import Runtime

    state = tmp_path / "data" / "worlds.json"
    state.parent.mkdir(parents=True)
    state.write_text('{"keep": true}', encoding="utf-8")
    fake: Any = SimpleNamespace(
        _world_state=state,
        worlds={},
        skills=SimpleNamespace(all=lambda: []),
        settings=SimpleNamespace(allow_external_tools=True),
    )

    _block_replace(monkeypatch)
    Runtime._save_world_state(fake)  # 写失败只记日志，不抛
    monkeypatch.undo()
    assert json.loads(state.read_text(encoding="utf-8")) == {"keep": True}
    assert _leftovers(state.parent) == []

    Runtime._save_world_state(fake)
    assert json.loads(state.read_text(encoding="utf-8")) == {}
    assert _leftovers(state.parent) == []


def test_cognition_store_save_is_atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from universal_agent.memory.cognition import CognitionStore

    store = CognitionStore(tmp_path)
    index = {
        "version": 1,
        "entries": {"a": {"path": "a.py"}},
        "ignore": [".ua/**"],
        "baseline": None,
    }
    store.save(index)
    assert json.loads(store.index_path.read_text(encoding="utf-8")) == index
    assert _leftovers(store.index_path.parent) == []
    if _POSIX:
        assert _mode(store.index_path) == 0o600  # 新建状态文件为私有权限（已知非阻断项）

    old_raw = store.index_path.read_text(encoding="utf-8")
    _block_replace(monkeypatch)
    with pytest.raises(PermissionError):
        store.save({"version": 1, "entries": {}, "ignore": [], "baseline": None})
    assert store.index_path.read_text(encoding="utf-8") == old_raw
    assert _leftovers(store.index_path.parent) == []


def test_llm_trace_trim_is_atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from universal_agent.observability.llm_trace import LlmTraceConfig, LlmTraceStore

    store = LlmTraceStore(
        LlmTraceConfig(enabled=True, root=tmp_path / "trace", max_records=10, retention_days=1)
    )
    now = time.time()
    old = {"request_id": "old", "started_ts": now - 2 * 86_400}
    new = {"request_id": "new", "started_ts": now}
    original = json.dumps(old) + "\n" + json.dumps(new) + "\n"
    store.path.write_text(original, encoding="utf-8")

    _block_replace(monkeypatch)
    store._trim_locked()  # OSError 被吞掉：裁剪失败不破坏原文件
    monkeypatch.undo()
    assert store.path.read_text(encoding="utf-8") == original
    assert _leftovers(store.path.parent) == []

    store._trim_locked()
    assert [row["request_id"] for row in store._records()] == ["new"]
    assert _leftovers(store.path.parent) == []


def test_change_journal_record_backup_is_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "ws").mkdir()
    workspace = Workspace(tmp_path / "ws")
    journal = ChangeJournal(tmp_path / "changes", workspace=workspace)

    record = journal.record(
        path="a.txt",
        existed=True,
        before=b"before-bytes\x00\xff",
        sha_before="b",
        sha_after="a",
        tool="write_file",
        session_id="s1",
        after_size=1,
    )
    folder = journal.ensure_root() / record.id
    assert (folder / "before.bin").read_bytes() == b"before-bytes\x00\xff"
    assert (folder / "meta.json").is_file()
    assert _leftovers(folder) == []

    _block_replace(monkeypatch)
    with pytest.raises(PermissionError):
        journal.record(
            path="b.txt",
            existed=True,
            before=b"old",
            sha_before="o",
            sha_after="n",
            tool="write_file",
            session_id="s1",
            after_size=3,
        )
    monkeypatch.undo()
    for entry in journal.ensure_root().iterdir():
        if entry.name == record.id:
            continue
        # 替换失败不得留下半截 before.bin，也不得残留临时文件。
        assert not (entry / "before.bin").exists()
        assert _leftovers(entry) == []


def test_change_journal_pending_files_are_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "ws").mkdir()
    workspace = Workspace(tmp_path / "ws")
    journal = ChangeJournal(tmp_path / "changes", workspace=workspace)
    record = journal.record_pending(
        "note.txt", True, b"old", b"new\x00", "o", "n", "write_file", "s1"
    )
    folder = journal.ensure_root() / record.id
    assert (folder / "before.bin").read_bytes() == b"old"
    assert (folder / "after.bin").read_bytes() == b"new\x00"
    assert _leftovers(folder) == []

    _block_replace(monkeypatch)
    with pytest.raises(PermissionError):
        journal.record_pending("note.txt", True, b"old", b"new", "o", "n", "write_file", "s1")
    monkeypatch.undo()
    for entry in journal.ensure_root().iterdir():
        if entry.name == record.id:
            continue
        assert not (entry / "before.bin").exists()
        assert not (entry / "after.bin").exists()
        assert _leftovers(entry) == []
