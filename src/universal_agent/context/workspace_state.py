"""工作台感知（P1-C1）：把当前工作区状态以**轻量动态上下文**注入提示。

每轮开头由 `observe()` 失效、下一次 `contribute()` 现算（与 `AgentsMdSource` 同模式），
输出固定几行、整体有界（默认 ≤ 700 字）：

    工作区：<绝对路径>
    Git：分支 <branch> · 未提交改动 <n> 项（仅跟踪文件）
    活动任务：<id · 名称 · 步骤进度 · 状态>
    最近变更：<工具 路径 [状态]；…（≤5 条）>

任何一项探取失败都**只省略该行**，绝不让提示词构建失败：
- git 信息只在 `<root>/.git` 存在时尽力而为（读 `HEAD` 得分支；`git status --porcelain -uno`
  数未提交的跟踪文件；命令缺失/超时/非零退出 → dirty=None，整个探测不可得 → 省略 Git 行）；
- 活动任务 / 最近变更摘要由 bootstrap 闭包注入（`context` 域不 import `task`/`tool`），
  闭包抛异常、返回空值或非字符串 → 省略对应行。

本模块只依赖标准库、`kernel.text` 截断原语与 `model.prompt`（`ContextSource` / `SourceBlock`）。
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from universal_agent.kernel.text import clip_text
from universal_agent.model.prompt import (
    ContextSource,
    SourceBlock,
)

# 整体字符上限：只给"我现在在哪、在做什么、最近改了什么"的定位信息，不做任务详情转储。
DEFAULT_MAX_CHARS = 700
# git status 探测超时（秒）：宁可省略这一行，也不能把每轮提示构建卡住。
GIT_PROBE_TIMEOUT_S = 0.5
# 最近变更最多列几条。
RECENT_CHANGE_LIMIT = 5

RootSpec = str | Path | Callable[[], str | Path]
GitProbe = Callable[[Path], tuple[str, int | None] | None]


def _read_git_head(git_dir: Path) -> str | None:
    """从 `<git_dir>/HEAD` 读分支/短 sha；文件缺失或读不动 → None。"""
    try:
        text = (git_dir / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text:
        return None
    if text.startswith("ref:"):
        ref = text[len("ref:") :].strip()
        if not ref:
            return None
        if ref.startswith("refs/heads/"):
            return ref[len("refs/heads/") :]
        return ref.rsplit("/", 1)[-1]
    # 分离 HEAD：直接是对象 id，取短 sha（7 位）。
    return text[:7]


def _resolve_git_dir(root: Path) -> Path | None:
    """解析 `.git` 目录；`.git` 是文件（worktree / 子模块链接）时按 `gitdir:` 找。"""
    dot_git = root / ".git"
    try:
        if dot_git.is_dir():
            return dot_git
        if dot_git.is_file():
            content = dot_git.read_text(encoding="utf-8", errors="replace")
            for line in content.splitlines():
                stripped = line.strip()
                if stripped.startswith("gitdir:"):
                    raw = stripped[len("gitdir:") :].strip()
                    if not raw:
                        return None
                    candidate = Path(raw)
                    if not candidate.is_absolute():
                        candidate = root / candidate
                    return candidate.resolve()
    except OSError:
        return None
    return None


def probe_git(root: str | Path) -> tuple[str, int | None] | None:
    """尽力探测 `(branch, dirty_count)`；没有 `.git`/读不到/命令失败 → None 或 dirty=None。

    - 只在 `<root>/.git` 存在时工作（不存在 → None，普通目录零开销）；
    - 分支读 `<git_dir>/HEAD`：`ref: refs/heads/<name>` → `<name>`，否则取短 sha 前 7 位；
      `.git` 是文件（worktree 链接）时按 `gitdir:` 解析，解析不到就只省分支部分；
    - `dirty_count` 用 `git status --porcelain -uno` 数非空行；任何异常（命令缺失、超时、
      非零退出）都降级为 `None`，绝不抛出，也不阻断提示词构建。
    """
    root_path = Path(root).expanduser()
    try:
        if not (root_path / ".git").exists():
            return None
    except OSError:
        return None
    branch: str | None = None
    git_dir = _resolve_git_dir(root_path)
    if git_dir is not None:
        branch = _read_git_head(git_dir)
    dirty: int | None = None
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            ["git", "-C", str(root_path), "status", "--porcelain", "-uno"],
            capture_output=True,
            text=True,
            timeout=GIT_PROBE_TIMEOUT_S,
            check=False,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        completed = None
    if completed is not None and getattr(completed, "returncode", 1) == 0:
        stdout = getattr(completed, "stdout", "") or ""
        dirty = sum(1 for line in stdout.splitlines() if line.strip())
    if branch is None and dirty is None:
        return None
    return (branch or "", dirty)


def _fit_lines(lines: list[str], max_chars: int) -> str:
    """按完整行装箱到 `max_chars` 内；至少保留「工作区：」一行（超长时截断首行）。"""
    if max_chars <= 0:
        return lines[0]
    kept: list[str] = []
    used = 0
    for line in lines:
        cost = len(line) + (1 if kept else 0)
        if used + cost > max_chars:
            break
        kept.append(line)
        used += cost
    if not kept:
        first = lines[0]
        if max_chars == 1:
            return first[:1]
        return clip_text(first, max_chars, strip=False)
    body = "\n".join(kept)
    if len(kept) < len(lines) and len(body) + 2 <= max_chars:
        body += "\n…"
    return body


class WorkspaceStateSource(ContextSource):
    """当前工作台状态来源：每轮重算，输出一小段动态上下文。"""

    name = "workspace"

    def __init__(
        self,
        root: RootSpec,
        *,
        task_summary: Callable[[], str | None] | None = None,
        recent_changes: Callable[[], str | None] | None = None,
        git_probe: GitProbe | None = None,
        max_chars: int = DEFAULT_MAX_CHARS,
    ) -> None:
        self._root = root
        self._task_summary = task_summary
        self._recent_changes = recent_changes
        self._git_probe = git_probe
        self._max_chars = max_chars
        self._cache: SourceBlock | None = None
        self._fresh = False

    # —— ContextSource ——

    def observe(self, text: str) -> None:
        """每轮开头失效缓存：下一次 `contribute()` 现算，不跨轮复用旧状态。"""
        self._fresh = False
        self._cache = None

    def contribute(self) -> SourceBlock | None:
        if not self._fresh:
            self._cache = self._build()
            self._fresh = True
        return self._cache

    # —— 内部 ——

    def _root_path(self) -> Path:
        spec = self._root() if callable(self._root) else self._root
        try:
            return Path(spec).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return Path(spec)

    def _git_line(self, root: Path) -> str | None:
        prober: GitProbe = self._git_probe or probe_git
        try:
            info = prober(root)
        except Exception:
            return None
        if not isinstance(info, tuple) or len(info) != 2:
            return None
        branch, dirty = info
        parts: list[str] = []
        if isinstance(branch, str) and branch.strip():
            parts.append(f"分支 {branch.strip()}")
        if isinstance(dirty, int) and not isinstance(dirty, bool):
            parts.append(f"未提交改动 {dirty} 项（仅跟踪文件）")
        if not parts:
            return None
        return "Git：" + " · ".join(parts)

    @staticmethod
    def _callback_line(prefix: str, callback: Callable[[], str | None] | None) -> str | None:
        if callback is None:
            return None
        try:
            value = callback()
        except Exception:
            return None
        if not isinstance(value, str):
            return None
        text = " ".join(value.split())
        if not text:
            return None
        return f"{prefix}{text}"

    def _build(self) -> SourceBlock:
        root = self._root_path()
        lines = [f"工作区：{root}"]
        git_line = self._git_line(root)
        if git_line:
            lines.append(git_line)
        task_line = self._callback_line("活动任务：", self._task_summary)
        if task_line:
            lines.append(task_line)
        changes_line = self._callback_line("最近变更：", self._recent_changes)
        if changes_line:
            lines.append(changes_line)
        body = _fit_lines(lines, self._max_chars)
        return SourceBlock(title="工作台状态", body=body, name=self.name)


__all__ = [
    "DEFAULT_MAX_CHARS",
    "GIT_PROBE_TIMEOUT_S",
    "RECENT_CHANGE_LIMIT",
    "GitProbe",
    "RootSpec",
    "WorkspaceStateSource",
    "probe_git",
]
