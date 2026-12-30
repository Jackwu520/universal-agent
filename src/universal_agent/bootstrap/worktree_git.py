"""Git 工作树的 checkout、固定基线对比、共享文件复制、冲突预检与清理。"""

from __future__ import annotations

import contextlib
import fnmatch
import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# `.worktreeinclude`：逐行列出要从主仓复制进新工作树的 gitignore 文件/目录模式。
WORKTREE_INCLUDE_FILE = ".worktreeinclude"
# 共享文件复制上限：超过即失败并回滚，避免误写宽模式把整个依赖目录拷进来。
MAX_INCLUDE_FILES = 2_000
MAX_INCLUDE_BYTES = 256 * 1024 * 1024
# base drift 摘要里最多列出的最近提交数。
BASE_DRIFT_LOG_LIMIT = 5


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


def remove_git_worktree(repo: Path, worktree: Path, *, delete_branch: str | None = None) -> None:
    """清理已终结任务的 Git worktree：删除工作目录与注册信息，默认保留分支。"""
    target = Path(worktree)
    if target.exists() or target.is_symlink():
        _git(repo, "worktree", "remove", "--force", "--", str(target))
    else:
        # 目录已不在：清掉 worktree 注册残留，避免列表里留死条目。
        _git(repo, "worktree", "prune")
    wrapper = target.parent
    if wrapper != Path(repo) and wrapper.is_dir():
        with contextlib.suppress(OSError):
            wrapper.rmdir()  # 只删除空的外层包裹目录
    if delete_branch:
        _git(repo, "branch", "-D", "--", delete_branch)


# —— base drift：主仓 HEAD 相对工作树基线领先多少 ——


def git_base_drift(
    repo: Path, base: str | None, *, limit: int = BASE_DRIFT_LOG_LIMIT
) -> dict[str, Any]:
    """主仓 HEAD 相对基线提交 `base` 领先的提交数与最近若干条摘要（失败按 0 处理）。"""
    head = git_head_commit(repo)
    if not base or head is None or base == head:
        return {"behind": 0, "commits": [], "head": head or ""}
    try:
        raw = _git(repo, "rev-list", "--count", f"{base}..HEAD")
        behind = int(raw.decode("ascii").strip() or "0")
    except (GitWorktreeError, ValueError):
        return {"behind": 0, "commits": [], "head": head}
    commits: list[str] = []
    if behind > 0 and limit > 0:
        try:
            log_raw = _git(repo, "log", f"-n{limit}", "--format=%h %s", f"{base}..HEAD")
        except GitWorktreeError:
            log_raw = b""
        commits = [
            line.strip() for line in log_raw.decode("utf-8", "replace").splitlines() if line.strip()
        ]
    return {"behind": behind, "commits": commits, "head": head}


# —— `.worktreeinclude`：把主仓本地文件（.env 等 gitignore 文件）带进新工作树 ——


def parse_worktree_include(text: str) -> list[str]:
    """解析 `.worktreeinclude`：每行一个模式，`#` 注释与空行忽略，`!` 表示排除。"""
    patterns: list[str] = []
    for line in text.splitlines():
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        patterns.append(item)
    return patterns


def _match_glob_segments(pattern: str, rel: str) -> bool:
    """按 `/` 分段匹配：`*` 不跨目录，`**` 匹配任意层（含零层）。"""
    pattern_parts = [part for part in pattern.split("/") if part]
    rel_parts = [part for part in rel.split("/") if part]

    def match(pi: int, ri: int) -> bool:
        if pi == len(pattern_parts):
            return ri == len(rel_parts)
        segment = pattern_parts[pi]
        if segment == "**":
            return any(match(pi + 1, k) for k in range(ri, len(rel_parts) + 1))
        if ri >= len(rel_parts):
            return False
        return fnmatch.fnmatchcase(rel_parts[ri], segment) and match(pi + 1, ri + 1)

    return match(0, 0)


def _include_match_one(pattern: str, rel: str) -> bool:
    raw = pattern.strip()
    if not raw:
        return False
    if raw.endswith("/"):
        raw = raw + "**"
    if raw.startswith("./"):
        raw = raw[2:]
    raw = raw.lstrip("/")
    if not raw:
        return False
    if "/" not in raw:
        # gitignore 风格：不含 `/` 的模式匹配任意层级的同名文件/目录。
        return any(fnmatch.fnmatchcase(part, raw) for part in rel.split("/"))
    return _match_glob_segments(raw, rel)


def worktree_include_matches(patterns: Sequence[str], rel: str) -> bool:
    """按出现顺序匹配仓库相对路径（`!` 排除项可覆盖前面的包含项）。"""
    matched = False
    for pattern in patterns:
        item = pattern.strip()
        if not item:
            continue
        negate = item.startswith("!")
        if negate:
            item = item[1:].strip()
        if _include_match_one(item, rel):
            matched = not negate
    return matched


def read_worktree_include(repo: Path) -> list[str]:
    """读取仓库根 `.worktreeinclude` 的模式列表；不存在/不可读按空处理。"""
    path = repo / WORKTREE_INCLUDE_FILE
    try:
        return parse_worktree_include(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return []


def list_gitignored_files(repo: Path) -> list[str]:
    """列出主仓里被 gitignore 忽略的本地文件（相对路径）。"""
    raw = _git(repo, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    return sorted(os.fsdecode(item) for item in raw.split(b"\0") if item)


def copy_worktree_includes(repo: Path, worktree: Path, patterns: Sequence[str]) -> list[str]:
    """把主仓里被忽略且命中模式的本地文件复制进 worktree，返回复制清单。

    只复制 gitignore 忽略的文件：未跟踪但未忽略的文件进工作树会被算作任务新增改动，
    污染待审 diff。超过规模上限时回滚已复制文件并抛 `GitWorktreeError`。
    """
    if not patterns:
        return []
    copied: list[str] = []
    total_bytes = 0
    try:
        for rel in list_gitignored_files(repo):
            if not worktree_include_matches(patterns, rel):
                continue
            source = repo / rel
            if source.is_symlink() or not source.is_file():
                continue
            size = source.stat().st_size
            if len(copied) + 1 > MAX_INCLUDE_FILES or total_bytes + size > MAX_INCLUDE_BYTES:
                raise GitWorktreeError(
                    f".worktreeinclude 命中文件超过上限（文件 ≤ {MAX_INCLUDE_FILES}、"
                    f"总大小 ≤ {MAX_INCLUDE_BYTES // (1024 * 1024)} MiB）"
                )
            target = worktree / rel
            if not target.resolve().is_relative_to(worktree.resolve()):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            copied.append(rel)
            total_bytes += size
    except (OSError, shutil.Error) as exc:
        for rel in copied:
            with contextlib.suppress(OSError):
                (worktree / rel).unlink()
        raise GitWorktreeError(f"复制 .worktreeinclude 文件失败：{exc}") from exc
    return copied


def apply_worktree_includes(repo: Path, worktree: Path) -> list[str]:
    """按主仓根的 `.worktreeinclude` 复制共享本地文件；没有该文件时为空操作。"""
    patterns = read_worktree_include(repo)
    if not patterns:
        return []
    return copy_worktree_includes(repo, worktree, patterns)


# —— 合并冲突预检 ——


def _git_worktree_differs(repo: Path, base: str, rel: str) -> bool:
    """主仓工作区文件相对基线提交 `base` 是否有差异。

    走 `git diff --quiet` 而不是自己读文件比字节：Git 会应用换行过滤等规则，
    避免 Windows autocrlf 下把「内容未变」误判成上游已修改。
    """
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    command = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "diff",
        "--quiet",
        "--no-ext-diff",
        "--no-textconv",
        base,
        "--",
        rel,
    ]
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            command,
            cwd=repo,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            check=False,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return True  # 判定失败按「有改动」保守处理
    return result.returncode != 0


def _read_bytes_or_none(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def git_merge_conflicts(
    repo: Path, worktree: Path, base: str, changes: dict[str, list[str]]
) -> list[dict[str, str]]:
    """合并预检：主仓在当前基点之后是否也改动过同一文件（直接落盘会覆盖他人改动）。

    工作树改动相对提交 `base`；主仓当前文件若仍等于 `base` 版本则可安全落盘。
    返回 `[{"path", "action", "reason"}]`，空列表表示无冲突。只做内容级判断，
    不含重命名（`git_worktree_changes` 也按 `--no-renames` 计算）。
    """
    conflicts: list[dict[str, str]] = []
    for rel in changes.get("modified", []):
        current = _read_bytes_or_none(repo / rel)
        if current is None:
            conflicts.append({"path": rel, "action": "modified", "reason": "upstream_deleted"})
            continue
        if _read_bytes_or_none(worktree / rel) == current:
            continue  # 双方改成了同一内容：合并不会覆盖差异
        if not _git_worktree_differs(repo, base, rel):
            continue
        conflicts.append({"path": rel, "action": "modified", "reason": "upstream_modified"})
    for rel in changes.get("added", []):
        current = _read_bytes_or_none(repo / rel)
        if current is None:
            continue
        if _read_bytes_or_none(worktree / rel) == current:
            continue
        conflicts.append({"path": rel, "action": "added", "reason": "already_exists"})
    for rel in changes.get("deleted", []):
        current = _read_bytes_or_none(repo / rel)
        if current is None:
            continue  # 主仓已删，无需再删
        if not _git_worktree_differs(repo, base, rel):
            continue
        conflicts.append({"path": rel, "action": "deleted", "reason": "upstream_modified"})
    return conflicts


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
