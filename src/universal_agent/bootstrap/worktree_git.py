"""Git 工作树的 checkout、固定基线对比和非破坏性归档。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any


class GitWorktreeError(Exception):
    pass


def _git(root: Path, *args: str) -> bytes:
    # 命令只操作指定的仓库，不继承调用 shell 里的 Git 目录、索引或配置覆盖。
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    command = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "submodule.recurse=false",
        *args,
    ]
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result: subprocess.CompletedProcess[bytes] = subprocess.run(
            command,
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            check=False,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitWorktreeError(str(exc)) from exc
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()[:500]
        raise GitWorktreeError(detail or f"Git 返回退出码 {result.returncode}")
    return result.stdout


def git_root(path: Path) -> Path | None:
    """返回 `path` 所属 Git 仓库根目录；不是仓库时返回 None。"""
    try:
        return Path(
            os.fsdecode(_git(path, "rev-parse", "--show-toplevel").rstrip(b"\r\n"))
        ).resolve()
    except GitWorktreeError:
        return None


def git_head_commit(path: Path) -> str | None:
    """返回 HEAD 指向的提交；空仓库或无有效提交时返回 None。"""
    try:
        return (
            _git(path, "rev-parse", "--verify", "--end-of-options", "HEAD^{commit}")
            .decode("ascii")
            .strip()
        )
    except GitWorktreeError:
        return None


def create_git_worktree(source: Path, target: Path, branch: str, base_ref: str) -> str:
    root = Path(os.fsdecode(_git(source, "rev-parse", "--show-toplevel").rstrip(b"\r\n")))
    if root.resolve() != source.resolve():
        raise GitWorktreeError("请从 Git 仓库根目录创建工作树")
    ref = base_ref or "HEAD"
    commit = _git(source, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    base = commit.decode("ascii").strip()
    target.parent.mkdir(parents=True)
    _git(source, "worktree", "add", "-b", branch, "--", str(target), base)
    return base


def move_git_worktree(source: Path, worktree: Path, destination: Path) -> None:
    # Git 同时更新工作树文件里的 gitdir 链接以及公共目录的注册信息。
    _git(source, "worktree", "move", "--", str(worktree), str(destination))


def git_worktree_changes(worktree: Path, base: str) -> dict[str, list[str]]:
    status = _git(
        worktree,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--name-status",
        "-z",
        base,
        "--",
    ).split(b"\0")
    groups = {"added": set[str](), "modified": set[str](), "deleted": set[str]()}
    for code, path in zip(status[0:-1:2], status[1:-1:2], strict=True):
        kind = {b"A": "added", b"D": "deleted"}.get(code, "modified")
        groups[kind].add(os.fsdecode(path))
    untracked = {
        os.fsdecode(path)
        for path in _git(worktree, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0")
        if path
    }
    # index 里删除后又重建了同名的未跟踪文件，应继续拿原文件比较。
    recreated = groups["deleted"] & untracked
    groups["deleted"] -= recreated
    groups["modified"] |= recreated
    groups["added"] |= untracked - groups["modified"]
    return {kind: sorted(paths) for kind, paths in groups.items()}


def read_git_baseline(
    worktree: Path, base: str, relative_path: str, max_bytes: int
) -> tuple[str | None, str]:
    obj = f"{base}:{relative_path}"
    try:
        if int(_git(worktree, "cat-file", "-s", obj)) > max_bytes:
            return None, "too_large"
        raw = _git(worktree, "cat-file", "blob", obj)
    except (GitWorktreeError, ValueError):
        return None, "unreadable"
    if b"\0" in raw[:8192]:
        return None, "binary"
    try:
        return raw.decode("utf-8"), ""
    except UnicodeDecodeError:
        return None, "non_text"


def git_stage_all(worktree: Path) -> None:
    """把 worktree 里全部改动（含新增/删除/未跟踪）暂存，便于生成完整待审 diff。"""
    _git(worktree, "add", "-A", "--", ".")


def git_staged_diff(worktree: Path, base: str, *, max_chars: int = 200_000) -> tuple[str, bool]:
    """返回 worktree 相对基线提交的暂存 diff 文本（超长截断并标记）。

    只用于给用户审阅的展示；合并落盘按文件逐个走变更台账，不直接应用这段文本。
    """
    raw = _git(
        worktree,
        "diff",
        "--cached",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        base,
        "--",
    )
    text = raw.decode("utf-8", errors="replace")
    if len(text) > max_chars:
        return text[:max_chars] + "\n…（diff 过长，已截断）", True
    return text, False
