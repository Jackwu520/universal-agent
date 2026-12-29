"""P1-C1 `WorktreeManager`：目录快照、路由、对比/导出、归档与注册表。

覆盖口径：
- 拷贝遵守共享忽略规则（`.git`/`node_modules`/`__pycache__`/`.ua`/…）且跳过符号链接、
  不递归 data_dir；规模上限触发中止并把半成品归档到 `_trash/`（不物理删除）；
- `create` 复用注入的 `switch_workspace`、写会话磁盘 meta 的 `cwd`、调 `on_routed` 钩子；
  路由失败/写 meta 失败都回滚登记并归档半成品；
- `stat`/`export` 只读源目录：added/modified/deleted、截断、二进制/不可解码/过大跳过；
- `discard` 先切回源目录并归档快照（`_trash/`，全程不 `rmtree`），登记置 discarded；
- 注册表原子写、损坏容错、跨实例可重载；`managed_roots()` 只认 active 且存在且仍在
  worktrees 根下的目录（`_trash/`、根外路径、缺失目录、已归档记录一律不放行）。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from universal_agent.bootstrap import worktree_wiring
from universal_agent.bootstrap.worktree_wiring import (
    ACTIVE,
    DISCARDED,
    REGISTRY_FILENAME,
    TRASH_DIR,
    WORKTREES_DIRNAME,
    WorktreeManager,
)
from universal_agent.kernel.ids import SessionId
from universal_agent.session.store import JsonlStore, SessionMeta


def _make_source(tmp_path: Path) -> Path:
    source = tmp_path / "project"
    (source / "src").mkdir(parents=True)
    (source / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (source / "a.txt").write_text("hello\n", encoding="utf-8")
    (source / "b.txt").write_text("remove me\n", encoding="utf-8")
    return source


def _resolved(value: str | Path) -> Path:
    """同步小工具：async 用例里不直接做阻塞 Path 操作（ruff ASYNC240）。"""
    return Path(value).resolve()


def _is_dir(value: str | Path) -> bool:
    return Path(value).is_dir()


def _exists(value: str | Path) -> bool:
    return Path(value).exists()


def _child_names(directory: Path) -> list[str]:
    return sorted(entry.name for entry in directory.iterdir())


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "user.name=Worktree Test", "-c", "user.email=tests@example.invalid", *args],
        cwd=cwd,
        encoding="utf-8",
    ).strip()


def _commit_source(source: Path) -> str:
    _git(source, "init", "-b", "main")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "base")
    return _git(source, "rev-parse", "HEAD")


async def test_git_worktree_uses_fixed_commit_and_keeps_changes_after_archive(
    tmp_path: Path,
) -> None:
    env = _Harness(tmp_path)
    base = await asyncio.to_thread(_commit_source, env.source)
    await env.add_session("s1")
    original = env.source / "a.txt"
    original.write_text("保留原工作区的改动\n", encoding="utf-8")
    result = await env.manager.create(
        session_id="s1", label="开发目录", reason="", mode="git", base_ref="main"
    )
    assert result["ok"], result
    target = Path(result["path"])
    assert result["base_commit"] == base
    assert await env.cwd_of("s1") == str(target)
    assert await asyncio.to_thread(_git, target, "branch", "--show-current") == result["branch"]
    assert (target / "a.txt").read_text(encoding="utf-8").strip() == "hello"
    (target / "a.txt").write_text("Git branch change\n", encoding="utf-8")
    await asyncio.to_thread(_git, target, "commit", "-am", "change")
    (target / "b.txt").unlink()
    (target / "new.txt").write_text("untracked change\n", encoding="utf-8")
    snapshot_id = result["snapshot_id"]
    stat = await env.manager.stat(session_id="s1", snapshot_id=snapshot_id)
    assert (stat["added"], stat["deleted"], stat["modified"]) == (["new.txt"], ["b.txt"], ["a.txt"])
    preview = await env.manager.export(session_id="s1", snapshot_id=snapshot_id)
    assert "-hello" in preview["patch"] and "+Git branch change" in preview["patch"]
    assert "-remove me" in preview["patch"] and "+untracked change" in preview["patch"]
    assert "保留原工作区" not in preview["patch"]
    assert (
        env.new_manager().list_snapshots(session_id="s1")["snapshots"][0]["branch"]
        == result["branch"]
    )
    assert (await env.manager.stat(session_id="s2", snapshot_id=snapshot_id))["code"] == "denied"

    archived = await env.manager.discard(session_id="s1", snapshot_id=snapshot_id, reason="")
    assert archived["ok"], archived
    destination = Path(archived["archived_to"])
    assert destination.is_relative_to(env.worktrees_root / TRASH_DIR)
    assert env.current == env.source
    assert destination not in env.manager.managed_roots()
    assert await env.cwd_of("s1") == str(env.source)
    assert (
        await asyncio.to_thread(_git, destination, "branch", "--show-current") == result["branch"]
    )
    assert (destination / "new.txt").read_text(encoding="utf-8").strip() == "untracked change"
    assert original.read_text(encoding="utf-8").strip() == "保留原工作区的改动"


async def test_invalid_git_ref_leaves_route_and_branches_intact(tmp_path: Path) -> None:
    env = _Harness(tmp_path)
    await asyncio.to_thread(_commit_source, env.source)
    await env.add_session("s1")
    result = await env.manager.create(
        session_id="s1", label="", reason="", mode="git", base_ref="--not-a-ref"
    )
    assert result["ok"] is False
    assert env.current == env.source
    assert env.manager.list_snapshots(session_id="s1")["snapshots"] == []
    assert await asyncio.to_thread(_git, env.source, "branch", "--list", "ua/*") == ""


async def test_cancelled_git_creation_archives_worktree_without_switching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Harness(tmp_path)
    await asyncio.to_thread(_commit_source, env.source)
    await env.add_session("s1")
    checkout = worktree_wiring.create_git_worktree
    created, release = threading.Event(), threading.Event()

    def delayed_checkout(source: Path, target: Path, branch: str, base_ref: str) -> str:
        commit = checkout(source, target, branch, base_ref)
        created.set()
        assert release.wait(10)
        return commit

    monkeypatch.setattr(worktree_wiring, "create_git_worktree", delayed_checkout)
    pending = asyncio.create_task(
        env.manager.create(session_id="s1", label="cancel", reason="", mode="git")
    )
    try:
        assert await asyncio.to_thread(created.wait, 10)
    finally:
        pending.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert env.current == env.source
    assert env.manager.list_snapshots(session_id="s1")["snapshots"] == []
    [archived] = env.trash_entries()
    assert (
        await asyncio.to_thread(_git, archived / "cancel", "branch", "--show-current")
    ).startswith("ua/")


class _Harness:
    """最小装配：真实 JsonlStore + 可控 current_root / switch_workspace / on_routed。"""

    def __init__(
        self,
        tmp_path: Path,
        *,
        source: Path | None = None,
        data_dir: Path | None = None,
        switch_error: Exception | None = None,
        routed_error: Exception | None = None,
    ) -> None:
        self.data_dir = data_dir if data_dir is not None else tmp_path / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.source = (source if source is not None else _make_source(tmp_path)).resolve()
        self.store = JsonlStore(self.data_dir / "sessions")
        self.current = self.source
        self.switch_calls: list[Path] = []
        self.routed: list[tuple[str, str]] = []
        self.switch_error = switch_error
        self.routed_error = routed_error
        self.manager = self.new_manager()

    def new_manager(self) -> WorktreeManager:
        return WorktreeManager(
            data_dir=self.data_dir,
            store=self.store,
            current_root=lambda: self.current,
            switch_workspace=self._switch,
            on_routed=self._on_routed,
        )

    def _switch(self, path: Path) -> dict[str, Any]:
        self.switch_calls.append(Path(path).resolve())
        if self.switch_error is not None:
            raise self.switch_error
        self.current = Path(path).resolve()
        return {"path": str(self.current)}

    def _on_routed(self, session_id: str, path: str) -> None:
        if self.routed_error is not None:
            raise self.routed_error
        self.routed.append((session_id, path))

    @property
    def worktrees_root(self) -> Path:
        return self.data_dir / WORKTREES_DIRNAME

    @property
    def registry_path(self) -> Path:
        return self.worktrees_root / REGISTRY_FILENAME

    async def add_session(self, session_id: str, *, cwd: Path | None = None) -> None:
        await self.store.create(
            SessionMeta(
                session_id=session_id,
                created=datetime.now(UTC),
                cwd=str(cwd if cwd is not None else self.source),
            )
        )

    async def cwd_of(self, session_id: str) -> str | None:
        meta = await self.store.read_meta(SessionId(session_id))
        return meta.cwd

    def registry(self) -> dict[str, Any]:
        return json.loads(self.registry_path.read_text(encoding="utf-8"))

    def trash_entries(self) -> list[Path]:
        trash = self.worktrees_root / TRASH_DIR
        if not trash.is_dir():
            return []
        return sorted(trash.iterdir())


async def test_create_copies_workspace_switches_route_and_persists_registry(
    tmp_path: Path,
) -> None:
    env = _Harness(tmp_path)
    await env.add_session("s1")

    result = await env.manager.create(session_id="s1", label="My Snap/1", reason="试跑")

    assert result["ok"] is True
    snapshot_id = result["snapshot_id"]
    assert snapshot_id.startswith("wt_")
    target = Path(result["path"])
    assert target == env.worktrees_root / snapshot_id / "My Snap-1"
    assert result["label"] == "My Snap-1"
    assert result["source_workspace"] == str(env.source)
    assert result["files"] == 3
    assert (target / "src" / "main.py").read_text(encoding="utf-8") == "print('hi')\n"
    assert (target / "a.txt").read_text(encoding="utf-8") == "hello\n"
    # 路由：共用注入的 switch_workspace，overlay 钩子收到 (session, target)
    assert env.switch_calls == [_resolved(target)]
    assert env.current == _resolved(target)
    assert env.routed == [("s1", str(target))]
    assert _resolved(str(await env.cwd_of("s1"))) == _resolved(target)
    # 注册表原子落盘：内容正确且没有残留 .tmp
    registry = env.registry()
    assert list(registry["snapshots"]) == [snapshot_id]
    record = registry["snapshots"][snapshot_id]
    assert record["status"] == ACTIVE
    assert record["session_id"] == "s1"
    assert record["label"] == "My Snap-1"
    assert record["reason"] == "试跑"
    assert record["source_workspace"] == str(env.source)
    assert _resolved(record["path"]) == _resolved(target)
    assert not list(env.worktrees_root.glob("*.tmp"))
    assert env.manager.managed_roots() == frozenset({_resolved(target)})


async def test_create_skips_shared_ignore_rules(tmp_path: Path) -> None:
    source = tmp_path / "project"
    source.mkdir()
    (source / "keep.py").write_text("x = 1\n", encoding="utf-8")
    (source / "README.md").write_text("# demo\n", encoding="utf-8")
    ignored_dirs = [
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".next",
        "dist",
        "build",
        ".ua",
        ".idea",
        ".vscode",
    ]
    for name in ignored_dirs:
        directory = source / name
        directory.mkdir()
        (directory / "junk.bin").write_bytes(b"\x00junk")
    env = _Harness(tmp_path, source=source)
    await env.add_session("s1")

    result = await env.manager.create(session_id="s1", label="", reason="")

    assert result["ok"] is True
    target = Path(result["path"])
    assert target.name == "snap"  # 空标签回退默认值
    assert result["files"] == 2
    assert result["skipped"] == len(ignored_dirs)
    assert _child_names(target) == ["README.md", "keep.py"]


def test_copy_snapshot_skips_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "project"
    source.mkdir()
    (source / "real.txt").write_text("real\n", encoding="utf-8")
    (source / "link.txt").write_text("looks like a file\n", encoding="utf-8")
    target = tmp_path / "copy"

    class _FakeScandir:
        def __init__(self, entries: list[Any]) -> None:
            self._entries = entries

        def __enter__(self) -> _FakeScandir:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

        def __iter__(self) -> Any:
            return iter(self._entries)

    class _FakeSymlinkEntry:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.name = inner.name
            self.path = inner.path

        def is_symlink(self) -> bool:
            return True

        def is_dir(self, follow_symlinks: bool = True) -> bool:
            return False

        def is_file(self, follow_symlinks: bool = True) -> bool:
            return False

        def stat(self, follow_symlinks: bool = True) -> os.stat_result:
            return self._inner.stat(follow_symlinks=follow_symlinks)

    real_scandir = os.scandir

    def fake_scandir(path: Any) -> _FakeScandir:
        with real_scandir(path) as iterator:
            entries = list(iterator)
        if Path(path) == source:
            entries = [
                _FakeSymlinkEntry(entry) if entry.name == "link.txt" else entry for entry in entries
            ]
        return _FakeScandir(entries)

    monkeypatch.setattr(worktree_wiring.os, "scandir", fake_scandir)
    manager = WorktreeManager(
        data_dir=tmp_path / "data",
        store=JsonlStore(tmp_path / "data" / "sessions"),
        current_root=lambda: source,
        switch_workspace=lambda path: {"path": str(path)},
    )
    stats = manager._copy_snapshot(source, target)
    assert stats["files"] == 1
    assert stats["skipped"] == 1
    assert stats["bytes"] == (source / "real.txt").stat().st_size
    assert (target / "real.txt").read_text(encoding="utf-8") == "real\n"
    assert not (target / "link.txt").exists()


async def test_create_does_not_recurse_into_data_dir_under_workspace(tmp_path: Path) -> None:
    source = tmp_path / "project"
    source.mkdir()
    (source / "keep.txt").write_text("keep\n", encoding="utf-8")
    data_dir = source / "_internal"
    env = _Harness(tmp_path, source=source, data_dir=data_dir)
    await env.add_session("s1")

    result = await env.manager.create(session_id="s1", label="snap", reason="")

    assert result["ok"] is True
    target = Path(result["path"])
    assert (target / "keep.txt").exists()
    assert not (target / "_internal").exists()


async def test_create_aborts_over_scale_limit_and_archives_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "project"
    source.mkdir()
    for index in range(4):
        (source / f"f{index}.txt").write_text("x" * 10, encoding="utf-8")
    env = _Harness(tmp_path, source=source)
    await env.add_session("s1")
    monkeypatch.setattr(worktree_wiring, "MAX_FILES", 2)

    result = await env.manager.create(session_id="s1", label="snap", reason="")

    assert result["ok"] is False
    assert result["code"] == "failed"
    assert "规模上限" in result["error"]
    # 半成品没有留在 worktrees 根下，而是被归档进 _trash（不物理删除）
    entries = env.trash_entries()
    assert len(entries) == 1
    assert "_partial" in entries[0].name
    assert (entries[0] / "snap" / "f0.txt").exists()
    # 未切换路由、未改会话 cwd、未留 active 记录
    assert env.switch_calls == []
    assert env.routed == []
    assert await env.cwd_of("s1") == str(env.source)
    assert env.manager.list_snapshots(session_id="s1")["snapshots"] == []
    assert env.manager.managed_roots() == frozenset()


async def test_create_second_snapshot_for_same_session_blocked(tmp_path: Path) -> None:
    env = _Harness(tmp_path)
    await env.add_session("s1")
    first = await env.manager.create(session_id="s1", label="one", reason="")
    assert first["ok"] is True

    second = await env.manager.create(session_id="s1", label="two", reason="")

    assert second["ok"] is False
    assert second["code"] == "blocked"
    assert first["snapshot_id"] in second["error"]
    assert len(env.switch_calls) == 1
    assert len(env.manager.list_snapshots(session_id="s1")["snapshots"]) == 1


async def test_create_unknown_session_not_found(tmp_path: Path) -> None:
    env = _Harness(tmp_path)

    result = await env.manager.create(session_id="ghost", label="snap", reason="")

    assert result == {"ok": False, "code": "not_found", "error": "会话不存在：ghost"}
    assert env.switch_calls == []
    assert env.manager.list_snapshots(session_id="ghost")["snapshots"] == []


async def test_create_empty_session_invalid(tmp_path: Path) -> None:
    env = _Harness(tmp_path)

    result = await env.manager.create(session_id="", label="snap", reason="")

    assert result["ok"] is False
    assert result["code"] == "invalid"


async def test_create_switch_failure_rolls_back_registry_and_archives(tmp_path: Path) -> None:
    env = _Harness(tmp_path, switch_error=RuntimeError("白名单拒绝"))
    await env.add_session("s1")

    result = await env.manager.create(session_id="s1", label="snap", reason="")

    assert result["ok"] is False
    assert result["code"] == "failed"
    assert "切换" in result["error"]
    assert env.registry()["snapshots"] == {}
    assert env.manager.list_snapshots(session_id="s1")["snapshots"] == []
    assert env.manager.managed_roots() == frozenset()
    entries = env.trash_entries()
    assert len(entries) == 1 and "_partial" in entries[0].name
    assert await env.cwd_of("s1") == str(env.source)
    assert env.routed == []


async def test_create_on_routed_hook_failure_still_succeeds(tmp_path: Path) -> None:
    env = _Harness(tmp_path, routed_error=RuntimeError("宿主钩子炸了"))
    await env.add_session("s1")

    result = await env.manager.create(session_id="s1", label="snap", reason="")

    assert result["ok"] is True
    assert _resolved(str(await env.cwd_of("s1"))) == _resolved(result["path"])
    assert env.manager.managed_roots() == frozenset({_resolved(result["path"])})


async def test_stat_reports_added_modified_deleted_against_source(tmp_path: Path) -> None:
    env = _Harness(tmp_path)
    await env.add_session("s1")
    created = await env.manager.create(session_id="s1", label="snap", reason="")
    snapshot = Path(created["path"])
    (snapshot / "a.txt").write_text("hello world\n", encoding="utf-8")
    (snapshot / "new.txt").write_text("brand new\n", encoding="utf-8")
    (snapshot / "b.txt").unlink()

    result = await env.manager.stat(session_id="s1", snapshot_id=created["snapshot_id"])

    assert result["ok"] is True
    assert result["is_current"] is True
    assert result["status"] == ACTIVE
    assert result["added"] == ["new.txt"]
    assert result["modified"] == ["a.txt"]
    assert result["deleted"] == ["b.txt"]
    assert result["added_total"] == 1
    assert result["modified_total"] == 1
    assert result["deleted_total"] == 1
    assert result["truncated"] is False
    # 只读：源目录没有被快照里的改动污染
    assert (env.source / "a.txt").read_text(encoding="utf-8") == "hello\n"
    assert not (env.source / "new.txt").exists()
    assert (env.source / "b.txt").exists()


async def test_stat_truncates_long_lists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _Harness(tmp_path)
    await env.add_session("s1")
    created = await env.manager.create(session_id="s1", label="snap", reason="")
    snapshot = Path(created["path"])
    for index in range(4):
        (snapshot / f"extra_{index}.txt").write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(worktree_wiring, "STAT_LIST_LIMIT", 2)

    result = await env.manager.stat(session_id="s1", snapshot_id=created["snapshot_id"])

    assert result["ok"] is True
    assert result["added_total"] == 4
    assert len(result["added"]) == 2
    assert result["truncated"] is True


async def test_stat_and_export_ownership_and_unknown_ids(tmp_path: Path) -> None:
    env = _Harness(tmp_path)
    await env.add_session("s1")
    await env.add_session("s2")
    created = await env.manager.create(session_id="s1", label="snap", reason="")
    snapshot_id = created["snapshot_id"]

    # 别人的快照：denied；不存在的：not_found
    for method in (env.manager.stat, env.manager.export):
        denied = await method(session_id="s2", snapshot_id=snapshot_id)
        assert denied["ok"] is False
        assert denied["code"] == "denied"
        missing = await method(session_id="s1", snapshot_id="wt_deadbeef")
        assert missing["ok"] is False
        assert missing["code"] == "not_found"


async def test_export_previews_diff_readonly_and_skips_untextual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Harness(tmp_path)
    await env.add_session("s1")
    created = await env.manager.create(session_id="s1", label="snap", reason="")
    snapshot = Path(created["path"])
    (snapshot / "a.txt").write_text("hello world\n", encoding="utf-8")
    (snapshot / "bin.dat").write_bytes(b"\x00\x01\x02binary")
    (snapshot / "bad.txt").write_bytes(b"\xff\xfe\xfd")
    monkeypatch.setattr(worktree_wiring, "MAX_DIFF_FILE_BYTES", 64)
    (snapshot / "big.txt").write_text("x" * 200, encoding="utf-8")

    result = await env.manager.export(session_id="s1", snapshot_id=created["snapshot_id"])

    assert result["ok"] is True
    assert result["is_current"] is True
    patch = result["patch"]
    assert "--- a/a.txt" in patch
    assert "+++ b/a.txt" in patch
    assert "-hello" in patch
    assert "+hello world" in patch
    # 未改动的 b.txt 不进补丁；不可文本化的在 skipped 里如实上报
    assert "--- a/b.txt" not in patch
    skipped = {item["path"]: item["reason"] for item in result["skipped"]}
    assert skipped == {"bad.txt": "non_text", "big.txt": "too_large", "bin.dat": "binary"}
    assert result["added_total"] == 3
    assert result["modified_total"] == 1
    assert result["deleted_total"] == 0
    assert result["truncated"] is False
    # 只读源目录：源里的 a.txt 没被快照版本覆盖，也没有任何多余文件落盘
    assert (env.source / "a.txt").read_text(encoding="utf-8") == "hello\n"
    assert sorted(p.name for p in env.source.iterdir()) == ["a.txt", "b.txt", "src"]


async def test_export_truncates_patch_at_char_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _Harness(tmp_path)
    await env.add_session("s1")
    created = await env.manager.create(session_id="s1", label="snap", reason="")
    snapshot = Path(created["path"])
    (snapshot / "a.txt").write_text(
        "\n".join(f"changed line {index}" for index in range(80)) + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(worktree_wiring, "PATCH_MAX_CHARS", 80)

    result = await env.manager.export(session_id="s1", snapshot_id=created["snapshot_id"])

    assert result["ok"] is True
    assert result["truncated"] is True
    assert len(result["patch"]) <= 80
    assert result["patch"].startswith("--- a/a.txt")


async def test_discard_restores_source_archives_snapshot_and_never_rmtree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbidden_rmtree(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("discard 不得物理删除快照目录（应归档到 _trash/）")

    monkeypatch.setattr(shutil, "rmtree", _forbidden_rmtree)
    env = _Harness(tmp_path)
    await env.add_session("s1")
    created = await env.manager.create(session_id="s1", label="snap", reason="")
    snapshot = Path(created["path"])
    (snapshot / "a.txt").write_text("snapshot edit\n", encoding="utf-8")

    result = await env.manager.discard(
        session_id="s1", snapshot_id=created["snapshot_id"], reason="收工"
    )

    assert result["ok"] is True
    assert result["status"] == DISCARDED
    assert result["restored_workspace"] == str(env.source)
    assert result["current_workspace"] == str(env.source)
    archived = Path(result["archived_to"])
    assert archived.parent == (env.worktrees_root / TRASH_DIR)
    assert _is_dir(archived)
    assert (archived / "snap" / "a.txt").read_text(encoding="utf-8") == "snapshot edit\n"
    assert not _exists(snapshot)
    # 路由切回源目录 → 会话 cwd 回到源目录 → 钩子收到源目录
    assert env.current == env.source
    assert _resolved(str(await env.cwd_of("s1"))) == env.source
    assert env.routed[-1] == ("s1", str(env.source))
    # 登记置 discarded，不再放行受管根；归档目录不可再 stat
    record = env.registry()["snapshots"][created["snapshot_id"]]
    assert record["status"] == DISCARDED
    assert record["discard_reason"] == "收工"
    assert record["archived_to"] == str(archived)
    assert env.manager.managed_roots() == frozenset()
    listed = env.manager.list_snapshots(session_id="s1")["snapshots"]
    assert [item["status"] for item in listed] == [DISCARDED]
    again = await env.manager.discard(
        session_id="s1", snapshot_id=created["snapshot_id"], reason=""
    )
    assert again["ok"] is False
    assert again["code"] == "failed"
    stat = await env.manager.stat(session_id="s1", snapshot_id=created["snapshot_id"])
    assert stat["ok"] is False
    assert stat["code"] == "failed"


async def test_discard_when_not_current_only_archives(tmp_path: Path) -> None:
    env = _Harness(tmp_path)
    await env.add_session("s1")
    created = await env.manager.create(session_id="s1", label="snap", reason="")
    # 模拟用户已通过 UI 切回源目录（当前根不再是该快照）
    env.current = env.source
    switch_before = list(env.switch_calls)

    result = await env.manager.discard(
        session_id="s1", snapshot_id=created["snapshot_id"], reason=""
    )

    assert result["ok"] is True
    assert result["restored_workspace"] == ""
    assert result["current_workspace"] == str(env.source)
    assert env.switch_calls == switch_before
    assert _is_dir(result["archived_to"])
    assert not _exists(created["path"])


async def test_discard_other_session_denied(tmp_path: Path) -> None:
    env = _Harness(tmp_path)
    await env.add_session("s1")
    await env.add_session("s2")
    created = await env.manager.create(session_id="s1", label="snap", reason="")

    result = await env.manager.discard(
        session_id="s2", snapshot_id=created["snapshot_id"], reason="越权"
    )

    assert result["ok"] is False
    assert result["code"] == "denied"
    assert _is_dir(created["path"])
    assert env.manager.managed_roots() == frozenset({_resolved(created["path"])})


async def test_registry_reloads_across_manager_instances(tmp_path: Path) -> None:
    env = _Harness(tmp_path)
    await env.add_session("s1")
    created = await env.manager.create(session_id="s1", label="snap", reason="")

    reloaded = env.new_manager()
    listed = reloaded.list_snapshots(session_id="s1")

    assert listed["ok"] is True
    assert listed["current_root"] == str(_resolved(created["path"]))
    assert len(listed["snapshots"]) == 1
    item = listed["snapshots"][0]
    assert item["snapshot_id"] == created["snapshot_id"]
    assert item["current"] is True
    assert item["status"] == ACTIVE
    assert reloaded.managed_roots() == frozenset({_resolved(created["path"])})
    assert env.manager.list_snapshots(session_id="other")["snapshots"] == []


async def test_corrupt_registry_is_tolerated_and_rewritten(tmp_path: Path) -> None:
    env = _Harness(tmp_path)
    await env.add_session("s1")
    env.worktrees_root.mkdir(parents=True, exist_ok=True)
    env.registry_path.write_text("{ not json", encoding="utf-8")

    with_corrupt = env.new_manager()
    assert with_corrupt.list_snapshots(session_id="s1") == {
        "ok": True,
        "snapshots": [],
        "current_root": str(env.source),
    }
    assert with_corrupt.managed_roots() == frozenset()

    created = await with_corrupt.create(session_id="s1", label="snap", reason="")
    assert created["ok"] is True
    assert list(env.registry()["snapshots"]) == [created["snapshot_id"]]


def test_managed_roots_only_active_existing_dirs_inside_worktrees_root(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    worktrees = data_dir / WORKTREES_DIRNAME
    good = worktrees / "wt_good" / "snap"
    good.mkdir(parents=True)
    trash = worktrees / TRASH_DIR / "wt_trash_snap"
    trash.mkdir(parents=True)
    outside = tmp_path / "outside" / "snap"
    outside.mkdir(parents=True)
    records = {
        "wt_good": {"session_id": "s1", "status": ACTIVE, "path": str(good)},
        "wt_missing": {
            "session_id": "s1",
            "status": ACTIVE,
            "path": str(worktrees / "wt_missing" / "snap"),
        },
        "wt_outside": {"session_id": "s1", "status": ACTIVE, "path": str(outside)},
        "wt_trash": {"session_id": "s1", "status": ACTIVE, "path": str(trash)},
        "wt_discarded": {"session_id": "s1", "status": DISCARDED, "path": str(good)},
        "wt_bad_path": {"session_id": "s1", "status": ACTIVE, "path": ""},
    }
    worktrees.mkdir(parents=True, exist_ok=True)
    (worktrees / REGISTRY_FILENAME).write_text(json.dumps({"snapshots": records}), encoding="utf-8")
    manager = WorktreeManager(
        data_dir=data_dir,
        store=JsonlStore(data_dir / "sessions"),
        current_root=lambda: good,
        switch_workspace=lambda path: {"path": str(path)},
    )

    assert manager.managed_roots() == frozenset({good.resolve()})
    assert manager.worktrees_root == worktrees
    assert manager.is_internal_path(worktrees) is True
    assert manager.is_internal_path(good) is True
    assert manager.is_internal_path(trash) is True
    assert manager.is_internal_path(outside) is False
    assert manager.is_internal_path(tmp_path) is False
