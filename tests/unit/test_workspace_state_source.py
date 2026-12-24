"""P1-C1 工作台状态来源：`WorkspaceStateSource` 与 `probe_git`。

口径：固定几行（工作区 / Git / 活动任务 / 最近变更）、整体有界（默认 ≤ 700 字）；
每轮 `observe()` 失效重算；任何探取失败只省略对应行，绝不抛出；git 只在 `.git` 存在时
尽力而为（读 `HEAD` 得分支 + `git status --porcelain -uno` 数未提交的跟踪文件），
命令缺失/超时/非零退出一律降级。
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from universal_agent.context import workspace_state
from universal_agent.context.workspace_state import (
    DEFAULT_MAX_CHARS,
    GIT_PROBE_TIMEOUT_S,
    WorkspaceStateSource,
    probe_git,
)


def _block(
    root: Path,
    *,
    task_summary: Any = None,
    recent_changes: Any = None,
    git_probe: Any = None,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> Any:
    source = WorkspaceStateSource(
        root,
        task_summary=task_summary,
        recent_changes=recent_changes,
        git_probe=git_probe,
        max_chars=max_chars,
    )
    return source.contribute()


def test_source_name_title_and_workspace_only_line(tmp_path: Path) -> None:
    source = WorkspaceStateSource(tmp_path)
    assert source.name == "workspace"

    block = source.contribute()

    assert block is not None
    assert block.title == "工作台状态"
    assert block.name == "workspace"
    assert block.body == f"工作区：{tmp_path.resolve()}"
    assert DEFAULT_MAX_CHARS == 700
    assert GIT_PROBE_TIMEOUT_S == 0.5


def test_root_accepts_str_and_callable(tmp_path: Path) -> None:
    as_str = _block(str(tmp_path))
    assert as_str is not None
    assert as_str.body == f"工作区：{tmp_path.resolve()}"

    other = tmp_path / "other"
    other.mkdir()
    current = [tmp_path]
    source = WorkspaceStateSource(lambda: current[0])
    first = source.contribute()
    assert first is not None and first.body == f"工作区：{tmp_path.resolve()}"
    current[0] = other
    # 未 observe：缓存复用，不跨 contribute 重算
    cached = source.contribute()
    assert cached is not None and cached.body == f"工作区：{tmp_path.resolve()}"
    source.observe("下一轮")
    fresh = source.contribute()
    assert fresh is not None and fresh.body == f"工作区：{other.resolve()}"


def test_fake_git_probe_renders_branch_and_dirty_line(tmp_path: Path) -> None:
    seen: list[Path] = []

    def probe(root: Path) -> tuple[str, int | None]:
        seen.append(root)
        return ("main", 3)

    block = _block(tmp_path, git_probe=probe)

    assert block is not None
    assert block.body == (
        f"工作区：{tmp_path.resolve()}\nGit：分支 main · 未提交改动 3 项（仅跟踪文件）"
    )
    assert seen == [tmp_path.resolve()]


@pytest.mark.parametrize(
    ("probe_result", "expected_fragment"),
    [
        (("main", None), "Git：分支 main"),
        (("", 2), "Git：未提交改动 2 项（仅跟踪文件）"),
        (("feature/x", 0), "Git：分支 feature/x · 未提交改动 0 项（仅跟踪文件）"),
    ],
)
def test_git_line_degrades_to_available_parts(
    tmp_path: Path, probe_result: tuple[str, int | None], expected_fragment: str
) -> None:
    block = _block(tmp_path, git_probe=lambda root: probe_result)

    assert block is not None
    assert expected_fragment in block.body
    assert block.body.endswith(expected_fragment)


@pytest.mark.parametrize(
    "probe_result",
    [None, ("", None), ("   ", None), ("x", None, "y"), 42, (None, None)],
)
def test_git_line_omitted_when_probe_uninformative(tmp_path: Path, probe_result: Any) -> None:
    block = _block(tmp_path, git_probe=lambda root: probe_result)

    assert block is not None
    assert block.body == f"工作区：{tmp_path.resolve()}"


def test_git_probe_exception_is_swallowed(tmp_path: Path) -> None:
    def broken(root: Path) -> Any:
        raise RuntimeError("git probe exploded")

    block = _block(tmp_path, git_probe=broken)

    assert block is not None
    assert block.body == f"工作区：{tmp_path.resolve()}"


def test_task_and_recent_change_lines_ordered_after_git(tmp_path: Path) -> None:
    block = _block(
        tmp_path,
        git_probe=lambda root: ("main", 1),
        task_summary=lambda: "task_1 · 重构  登录\n流程 · 1/3 步完成 · in_progress",
        recent_changes=lambda: "edit_file src/a.py [applied]；write_file src/b.py [applied]",
    )

    assert block is not None
    lines = block.body.splitlines()
    assert lines[0] == f"工作区：{tmp_path.resolve()}"
    assert lines[1] == "Git：分支 main · 未提交改动 1 项（仅跟踪文件）"
    assert lines[2] == "活动任务：task_1 · 重构 登录 流程 · 1/3 步完成 · in_progress"
    assert lines[3] == "最近变更：edit_file src/a.py [applied]；write_file src/b.py [applied]"


@pytest.mark.parametrize("value", [None, "", "   \n\t ", 0, 42, ["x"]])
def test_empty_or_non_string_callbacks_are_omitted(tmp_path: Path, value: Any) -> None:
    block = _block(
        tmp_path,
        task_summary=lambda: value,
        recent_changes=lambda: value,
    )

    assert block is not None
    assert block.body == f"工作区：{tmp_path.resolve()}"


def test_callback_exceptions_are_swallowed(tmp_path: Path) -> None:
    def broken() -> str:
        raise ValueError("task store down")

    block = _block(tmp_path, task_summary=broken, recent_changes=broken)

    assert block is not None
    assert block.body == f"工作区：{tmp_path.resolve()}"


def test_observe_invalidates_and_recomputes_per_turn(tmp_path: Path) -> None:
    calls: list[int] = []
    labels = iter(["第一次任务", "第二次任务"])

    def task_summary() -> str:
        calls.append(1)
        return next(labels)

    source = WorkspaceStateSource(tmp_path, task_summary=task_summary)

    first = source.contribute()
    assert first is not None and "活动任务：第一次任务" in first.body
    again = source.contribute()
    assert again is first  # 未 observe：同一轮内复用缓存，不重复探测
    assert len(calls) == 1

    source.observe("用户又发了一条")
    second = source.contribute()
    assert second is not None
    assert "活动任务：第二次任务" in second.body
    assert len(calls) == 2
    assert second is not first


def test_output_is_bounded_by_max_chars(tmp_path: Path) -> None:
    long_task = "x" * 200
    workspace_line = f"工作区：{tmp_path.resolve()}"
    # 只够放下第一行加 10 个字符：后续整行一律不塞半截，只以省略号表示"还有内容"
    budget = len(workspace_line) + 10
    block = _block(
        tmp_path,
        git_probe=lambda root: ("main", 2),
        task_summary=lambda: long_task,
        recent_changes=lambda: "edit_file a.py [applied]",
        max_chars=budget,
    )

    assert block is not None
    assert len(block.body) <= budget
    assert block.body.startswith(workspace_line)
    assert "Git：" not in block.body
    assert "活动任务：" not in block.body
    assert block.body.endswith("…")


def test_very_small_max_chars_truncates_first_line(tmp_path: Path) -> None:
    block = _block(tmp_path, max_chars=12)

    assert block is not None
    assert len(block.body) == 12
    assert block.body.startswith("工作区：")
    assert block.body.endswith("…")


def test_probe_git_returns_none_without_git_dir_without_running_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("没有 .git 时不应调用 git 子进程")

    monkeypatch.setattr(workspace_state.subprocess, "run", _boom)

    assert probe_git(tmp_path) is None
    assert probe_git(tmp_path / "missing") is None


def test_probe_git_reads_branch_from_head_and_counts_dirty_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/feature/x\n", encoding="utf-8")
    recorded: list[dict[str, Any]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        recorded.append({"cmd": cmd, **kwargs})
        return SimpleNamespace(returncode=0, stdout=" M a.txt\n?? b.txt\n\n", stderr="")

    monkeypatch.setattr(workspace_state.subprocess, "run", fake_run)

    assert probe_git(tmp_path) == ("feature/x", 2)
    assert len(recorded) == 1
    call = recorded[0]
    assert call["cmd"] == ["git", "-C", str(tmp_path), "status", "--porcelain", "-uno"]
    assert call["timeout"] == GIT_PROBE_TIMEOUT_S
    assert call["check"] is False


def test_probe_git_detached_head_uses_short_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("0123456789abcdef0123456789abcdef01234567\n", encoding="utf-8")
    monkeypatch.setattr(
        workspace_state.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    assert probe_git(tmp_path) == ("0123456", 0)


def test_probe_git_resolves_gitdir_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_git = tmp_path / "real_git"
    real_git.mkdir()
    (real_git / "HEAD").write_text("ref: refs/heads/from-file\n", encoding="utf-8")
    project = tmp_path / "worktree"
    project.mkdir()
    (project / ".git").write_text("gitdir: ../real_git\n", encoding="utf-8")
    monkeypatch.setattr(
        workspace_state.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="M one.txt\n", stderr=""),
    )

    assert probe_git(project) == ("from-file", 1)


@pytest.mark.parametrize(
    "outcome",
    [
        {"returncode": 128, "stdout": "", "stderr": "fatal: not a git repository"},
        {"returncode": 1, "stdout": "ignored", "stderr": ""},
    ],
)
def test_probe_git_nonzero_status_keeps_branch_but_drops_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: dict[str, Any]
) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    monkeypatch.setattr(
        workspace_state.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(**outcome),
    )

    assert probe_git(tmp_path) == ("main", None)


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError("git not installed"),
        PermissionError("denied"),
        subprocess.TimeoutExpired(cmd="git", timeout=GIT_PROBE_TIMEOUT_S),
    ],
)
def test_probe_git_git_command_failures_degrade_without_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    def _raise(*args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(workspace_state.subprocess, "run", _raise)

    assert probe_git(tmp_path) == ("main", None)


def test_probe_git_no_head_and_failed_command_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".git").mkdir()

    def _raise(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError("git not installed")

    monkeypatch.setattr(workspace_state.subprocess, "run", _raise)

    assert probe_git(tmp_path) is None


def test_default_probe_on_real_non_git_directory_omits_git_line(tmp_path: Path) -> None:
    block = _block(tmp_path)

    assert block is not None
    assert "Git：" not in block.body
    assert block.body == f"工作区：{tmp_path.resolve()}"
