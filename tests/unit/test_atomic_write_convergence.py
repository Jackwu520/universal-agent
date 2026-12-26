"""17 处独立 tmp+replace 原子写收敛到 kernel/fs.py 后的关键语义固化。

覆盖：私有 0600 临时文件、目标权限保持/强制 0600、失败清理且不破坏旧目标、
异常文案与错误码、以及不残留 .tmp 文件。
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from universal_agent.attachment.store import ChatAttachmentStore
from universal_agent.config.settings import update_env_file
from universal_agent.interfaces.api.server import control_file, write_control
from universal_agent.kernel.errors import ConfigError
from universal_agent.kernel.fs import atomic_write_text
from universal_agent.model.catalog import ModelCatalog
from universal_agent.security.env_store import ENV_STORE_FILE_NAME, EnvVarStore
from universal_agent.session.store import BlobStore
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


def test_blob_store_put_uses_private_tmp_and_cleans_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = BlobStore(tmp_path / "blobs")
    digest = store.put(b"blob-bytes")
    assert store.get(digest) == b"blob-bytes"
    assert _leftovers(tmp_path / "blobs") == []
    if _POSIX:
        assert _mode(store.path_for(digest)) == 0o600

    real_write_bytes = Path.write_bytes
    tmp_modes: list[int] = []

    def tracking_write_bytes(self: Path, data: bytes) -> int:
        result = real_write_bytes(self, data)
        if ".tmp." in self.name:
            tmp_modes.append(_mode(self))
            raise OSError("simulated tmp write failure")
        return result

    monkeypatch.setattr(Path, "write_bytes", tracking_write_bytes)
    with pytest.raises(OSError, match="simulated tmp write failure"):
        store.put(b"other-bytes")
    monkeypatch.undo()
    assert tmp_modes == ([0o600] if _POSIX else tmp_modes)
    assert _leftovers(tmp_path / "blobs") == []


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
