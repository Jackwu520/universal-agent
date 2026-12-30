"""`bootstrap/worktree_git.py` P2 工作区补全：`.worktreeinclude`、base drift、合并冲突、清理。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from universal_agent.bootstrap.worktree_git import (
    GitWorktreeError,
    apply_worktree_includes,
    create_git_worktree,
    git_base_drift,
    git_merge_conflicts,
    git_worktree_changes,
    parse_worktree_include,
    remove_git_worktree,
    worktree_include_matches,
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "user.name=WT Test", "-c", "user.email=wt@example.invalid", *args],
        cwd=cwd,
        encoding="utf-8",
    ).strip()


def _repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.txt").write_text("alpha\n", encoding="utf-8")
    (repo / "b.txt").write_text("beta\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".env\nsecrets/\n", encoding="utf-8")
    (repo / ".worktreeinclude").write_text("# 共享本地文件\n.env\nsecrets/\n!secrets/tmp.log\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    base = _git(repo, "rev-parse", "HEAD")
    return repo, base


def test_worktree_include_patterns() -> None:
    assert parse_worktree_include("# c\n\n .env \nsecrets/\n!secrets/a\n") == [
        ".env",
        "secrets/",
        "!secrets/a",
    ]
    patterns = [".env", "secrets/", "!secrets/tmp.log", "config/*.local", "./root.txt"]
    assert worktree_include_matches(patterns, ".env")
    assert worktree_include_matches(patterns, "nested/.env")
    assert worktree_include_matches(patterns, "secrets/key.pem")
    assert worktree_include_matches(patterns, "secrets/nested/key.pem")
    assert not worktree_include_matches(patterns, "secrets/tmp.log")
    assert worktree_include_matches(patterns, "config/app.local")
    assert not worktree_include_matches(patterns, "config/sub/app.local")
    assert worktree_include_matches(patterns, "root.txt")
    assert not worktree_include_matches(patterns, "a.txt")
    assert not worktree_include_matches([], ".env")


def test_worktree_include_copies_only_ignored_files(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (repo / "secrets").mkdir()
    (repo / "secrets" / "key.pem").write_text("key\n", encoding="utf-8")
    (repo / "secrets" / "tmp.log").write_text("excluded\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("not ignored\n", encoding="utf-8")
    worktree = tmp_path / "wt" / "repo"
    create_git_worktree(repo, worktree, "ua-group/wt-test", "")
    copied = apply_worktree_includes(repo, worktree)
    assert copied == [".env", "secrets/key.pem"]
    assert (worktree / ".env").read_text(encoding="utf-8") == "SECRET=1\n"
    assert (worktree / "secrets" / "key.pem").is_file()
    assert not (worktree / "secrets" / "tmp.log").exists()
    assert not (worktree / "untracked.txt").exists()
    # 被忽略文件不应进入任务改动 diff。
    changes = git_worktree_changes(worktree, base)
    assert changes == {"added": [], "modified": [], "deleted": []}


def test_worktree_include_size_limit_rolls_back(tmp_path: Path) -> None:
    repo, _base = _repo(tmp_path)
    (repo / ".env").write_text("x" * 64, encoding="utf-8")
    worktree = tmp_path / "wt" / "repo"
    create_git_worktree(repo, worktree, "ua-group/wt-limit", "")
    from universal_agent.bootstrap import worktree_git

    monkeypatch_max = worktree_git.MAX_INCLUDE_BYTES
    worktree_git.MAX_INCLUDE_BYTES = 8
    try:
        with pytest.raises(GitWorktreeError):
            apply_worktree_includes(repo, worktree)
    finally:
        worktree_git.MAX_INCLUDE_BYTES = monkeypatch_max
    assert not (worktree / ".env").exists()


def test_git_base_drift_and_remove_worktree_keeps_branch(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    worktree = tmp_path / "wt" / "repo"
    create_git_worktree(repo, worktree, "ua-group/wt-drift", "")
    assert git_base_drift(repo, base) == {"behind": 0, "commits": [], "head": base}
    (repo / "c.txt").write_text("gamma\n", encoding="utf-8")
    _git(repo, "add", "c.txt")
    _git(repo, "commit", "-q", "-m", "upstream change")
    drift = git_base_drift(repo, base)
    assert drift["behind"] == 1
    assert drift["commits"] and "upstream change" in drift["commits"][0]
    assert drift["head"] != base
    # 失败容错：基线不存在按 0 处理。
    assert git_base_drift(repo, "0" * 40)["behind"] == 0
    assert git_base_drift(repo, None)["behind"] == 0

    remove_git_worktree(repo, worktree)
    assert not worktree.exists()
    assert not worktree.parent.exists()  # 空的 wrapper 目录一并删掉
    branches = _git(repo, "branch", "--format=%(refname:short)")
    assert "ua-group/wt-drift" in branches.splitlines()


def test_git_merge_conflicts_detects_overlapping_upstream_changes(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    worktree = tmp_path / "wt" / "repo"
    create_git_worktree(repo, worktree, "ua-group/wt-conflict", "")
    # worker 改 a.txt（modified）、新增 new.txt、删 b.txt；主仓同时改 a.txt 与新增 new.txt。
    (worktree / "a.txt").write_text("worker alpha\n", encoding="utf-8")
    (worktree / "new.txt").write_text("worker new\n", encoding="utf-8")
    (worktree / "b.txt").unlink()
    (repo / "a.txt").write_text("upstream alpha\n", encoding="utf-8")
    (repo / "new.txt").write_text("upstream new\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "upstream edits")
    changes = git_worktree_changes(worktree, base)
    conflicts = git_merge_conflicts(repo, worktree, base, changes)
    by_path = {item["path"]: item for item in conflicts}
    assert by_path["a.txt"] == {
        "path": "a.txt",
        "action": "modified",
        "reason": "upstream_modified",
    }
    assert by_path["new.txt"] == {
        "path": "new.txt",
        "action": "added",
        "reason": "already_exists",
    }
    # 主仓未动 b.txt：删除可安全落盘。
    assert "b.txt" not in by_path

    # 主仓也删了 b.txt：worker 的删除不再冲突。
    (repo / "b.txt").unlink()
    _git(repo, "commit", "-q", "-am", "upstream delete b")
    assert "b.txt" not in {
        item["path"] for item in git_merge_conflicts(repo, worktree, base, changes)
    }
