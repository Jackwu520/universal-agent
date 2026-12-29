"""隔离工作区接线：目录快照、原生 Git 工作树与会话路由。

两种模式共用注册表和路径路由。Git 模式从固定的提交创建独立分支，
对比不受源目录的未提交改动影响，归档由 Git 移动工作树并保留分支。

- `create` 按共享忽略规则把当前工作区拷贝到 `data_dir/worktrees/<snapshot_id>/<label>`，
  经注入的 `switch_workspace`（即 `Runtime.switch_workspace`）把共享 `Workspace` 根切到快照，
  并同步会话磁盘 meta 的 `cwd` + 调 `on_routed` 钩子（API 宿主更新常驻 log 内存里的 cwd）；
- `list` / `stat` 只读；`stat` 对比源目录与快照给出 added/deleted/modified 清单（截断）；
- `export` 对可判为文本的 added/modified 生成 unified diff 预览（只读源目录，不写回、不落盘
  到源目录；二进制/不可解码/过大跳过并记入 skipped）；
- `discard` 若当前根就是该快照，先切回源目录并同步会话 cwd，再把快照目录整体 `rename` 到
  `data_dir/worktrees/_trash/<snapshot_id>_<UTC时间戳>`——**不 `rmtree`**；注册表置
  `status="discarded"`；
- 注册表 `data_dir/worktrees/registry.json` 原子写（临时文件 + `replace`），构造时加载，
  缺失/损坏按空处理；`managed_roots()` 只返回 **registry 里 active 且目录仍存在、且仍位于
  worktrees 根下**的快照根，供 `Runtime.switch_workspace` / `_restore_workspace_choice`
  放行——受管根永远来自注册表，不信任外部输入。

规模上限（常量）：文件数 ≤ `MAX_FILES`、总字节 ≤ `MAX_TOTAL_BYTES`；超过则中止创建，
把半成品目录移入 `_trash/`（同样不物理删除）并返回错误。

隔离边界如实说明：只约束文件工具（`Workspace.resolve`）与相对路径命令（cwd 跟随当前根），
命令字符串里的绝对路径仍可能碰外部文件，不构成 OS 级沙箱（与既有执行层口径一致）。
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
from collections.abc import Callable, Coroutine, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from universal_agent.bootstrap.worktree_git import (
    GitWorktreeError,
    create_git_worktree,
    git_worktree_changes,
    move_git_worktree,
    read_git_baseline,
)
from universal_agent.kernel.errors import SessionError
from universal_agent.kernel.fs import atomic_write_text
from universal_agent.kernel.ids import SessionId
from universal_agent.session.store import JsonlStore

_LOGGER = logging.getLogger(__name__)

# 快照目录根（相对 data_dir）与注册表 / 归档目录名。
WORKTREES_DIRNAME = "worktrees"
REGISTRY_FILENAME = "registry.json"
TRASH_DIR = "_trash"

# 注册表记录状态闭集：活动（可路由/可对比）/ 已归档。
ACTIVE = "active"
DISCARDED = "discarded"

# 拷贝与对比共用的忽略规则：版本库元数据、依赖/缓存/构建产物、工具内部目录。
IGNORED_NAMES: frozenset[str] = frozenset(
    {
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
    }
)

# 规模上限：超过就中止创建（不做无界拷贝）。
MAX_FILES = 50_000
MAX_TOTAL_BYTES = 1 * 1024 * 1024 * 1024  # 1 GiB

# 快照目录短标签：默认 snap；过滤路径分隔符、Windows 非法字符与控制字符，保留中文等可读字符。
DEFAULT_LABEL = "snap"
LABEL_MAX_CHARS = 40
_UNSAFE_LABEL_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# stat 列表每类最多返回多少条（同时给总数，避免长清单撑爆工具结果）。
STAT_LIST_LIMIT = 50
# export 补丁文本总长上限（字符）；超出截断并标 truncated=True。
PATCH_MAX_CHARS = 20_000
# Git 基线需要逐文件读对象，避免大量二进制/空文件绕过补丁字符上限。
MAX_GIT_PREVIEW_FILES = 100
# 单个文件超过此大小不做补丁预览（记入 skipped），避免把超大文本读进内存。
MAX_DIFF_FILE_BYTES = 1_000_000
_HASH_CHUNK = 1024 * 1024


# 类型别名放在模块层：类里有一个名为 `list` 的公共方法（列快照），类体内注解直接写
# `list[...]` 会被 mypy 解析成那个方法而不是内置类型。
PathList = list[Path]
StrList = list[str]


class _SnapshotLimitError(Exception):
    """快照拷贝超过规模上限（内部用，转成 ok=False 的中文错误）。"""


def _fail(code: str, error: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "error": error}


def _sanitize_label(label: str) -> str:
    """把模型给的 label 规整为安全目录名：保留中文/字母数字，过滤路径分隔符与 `..`。"""
    text = _UNSAFE_LABEL_CHARS.sub("-", (label or "").strip())
    text = text.replace("\t", "-").replace("\n", "-").replace("\r", "-")
    while ".." in text:
        text = text.replace("..", "-")
    text = text.strip().rstrip(". ")
    if not text or set(text) <= {"-", "."}:
        return DEFAULT_LABEL
    text = text[:LABEL_MAX_CHARS].rstrip(". ")
    return text or DEFAULT_LABEL


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


class WorktreeManager:
    """目录快照管理器：注册表 + 拷贝 + 路由回调 + 对比/导出 + 归档。"""

    def __init__(
        self,
        *,
        data_dir: str | Path,
        store: JsonlStore,
        current_root: Callable[[], Path],
        switch_workspace: Callable[[Path], dict[str, Any]],
        on_routed: Callable[[str, str], None] | None = None,
        route_blocker: Callable[[str], str | None] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._data_dir = Path(data_dir).expanduser().resolve()
        self._worktrees_root = self._data_dir / WORKTREES_DIRNAME
        self._registry_path = self._worktrees_root / REGISTRY_FILENAME
        self._store = store
        self._current_root = current_root
        self._switch_workspace = switch_workspace
        self._on_routed = on_routed
        self._route_blocker = route_blocker
        self._mutation_lock = asyncio.Lock()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._records: dict[str, dict[str, Any]] = self._load_registry()

    # —— 公共查询（供 Runtime 放行受管快照根）——

    def managed_roots(self) -> frozenset[Path]:
        """registry 里 active、目录存在且仍位于 worktrees 根下的快照根（路径已 resolve）。"""
        try:
            root_resolved = self._worktrees_root.expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return frozenset()
        roots: set[Path] = set()
        for record in self._records.values():
            if record.get("status") != ACTIVE:
                continue
            raw_path = record.get("path")
            if not isinstance(raw_path, str) or not raw_path:
                continue
            try:
                candidate = Path(raw_path).expanduser().resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if not candidate.is_dir():
                continue
            try:
                relative = candidate.relative_to(root_resolved)
            except ValueError:
                continue
            if not relative.parts or relative.parts[0] == TRASH_DIR:
                continue
            roots.add(candidate)
        return frozenset(roots)

    @property
    def worktrees_root(self) -> Path:
        """内部根 `<data_dir>/worktrees/`（快照与回收站的落盘位置）。"""
        return self._worktrees_root

    def is_internal_path(self, path: str | Path) -> bool:
        """`path` 是否落在内部根下：快照目录与 `_trash/` 都不是用户工作区候选。

        解析失败按"不是内部路径"处理（调用方拿到的路径仍要过白名单/存在性判断）。
        """
        try:
            resolved = Path(path).expanduser().resolve()
            root = self._worktrees_root.expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return False
        return resolved == root or resolved.is_relative_to(root)

    def git_route(self, root: Path) -> tuple[str, Path] | None:
        """返回活动 Git 工作树的会话所有者和源目录。"""
        for record in self._records.values():
            if (
                record.get("mode") == "git"
                and record.get("status") == ACTIVE
                and Path(str(record["path"])) == root
            ):
                return str(record["session_id"]), Path(str(record["source_workspace"]))
        return None

    def list_snapshots(self, *, session_id: str) -> dict[str, Any]:
        """列出本会话的快照记录（含已归档），标出当前工作区对应的那条。"""
        current = self._safe_current_root()
        snapshots: list[dict[str, Any]] = []
        ordered = sorted(
            self._records.items(),
            key=lambda item: (str(item[1].get("created_at") or ""), item[0]),
            reverse=True,
        )
        for snapshot_id, record in ordered:
            if record.get("session_id") != session_id:
                continue
            raw_path = str(record.get("path") or "")
            resolved: Path | None = None
            if raw_path:
                try:
                    resolved = Path(raw_path).expanduser().resolve()
                except (OSError, RuntimeError, ValueError):
                    resolved = None
            snapshots.append(
                {
                    "snapshot_id": snapshot_id,
                    "label": str(record.get("label") or ""),
                    "path": raw_path,
                    "source_workspace": str(record.get("source_workspace") or ""),
                    "status": str(record.get("status") or ""),
                    "created_at": str(record.get("created_at") or ""),
                    "current": bool(current is not None and resolved == current),
                    **self._git_metadata(record),
                }
            )
        return {
            "ok": True,
            "snapshots": snapshots,
            "current_root": str(current) if current is not None else "",
        }

    # —— 同步路径解析辅助（async 方法不直接做阻塞的 Path 操作）——

    def _resolve_source_root(
        self, override: str | Path | None = None
    ) -> tuple[Path | None, dict[str, Any] | None]:
        """解析源工作区根：默认当前根，也可由新建会话显式指定 Git 仓库。"""
        try:
            source = (
                Path(override if override is not None else self._current_root())
                .expanduser()
                .resolve()
            )
        except (OSError, RuntimeError, ValueError) as exc:
            return None, _fail("failed", f"无法解析工作区：{exc}")
        if not source.is_dir():
            return None, _fail("failed", f"工作区不存在：{source}")
        return source, None

    @staticmethod
    def _record_paths(record: dict[str, Any]) -> tuple[Path, Path]:
        """从注册表记录恢复 `(快照路径, 源工作区路径)`（未做存在性检查）。"""
        snapshot = Path(str(record.get("path") or "")).expanduser()
        source = Path(str(record.get("source_workspace") or "")).expanduser()
        return snapshot, source

    def _resolve_pair(
        self, record: dict[str, Any], action_label: str
    ) -> tuple[tuple[Path, Path] | None, dict[str, Any] | None]:
        """对比/导出前解析并检查 `(快照, 源目录)` 都存在。"""
        snapshot, source = self._record_paths(record)
        if not snapshot.is_dir():
            return None, _fail("failed", f"快照目录不存在或已归档：{snapshot}")
        if not source.is_dir():
            return None, _fail("failed", f"源工作区不存在，无法{action_label}：{source}")
        return (snapshot, source), None

    def _restore_target(self, record: dict[str, Any]) -> tuple[Path | None, dict[str, Any] | None]:
        """丢弃当前快照前要切回的源工作区：不存在则拒绝并保留快照。"""
        source = Path(str(record.get("source_workspace") or "")).expanduser()
        if not source.is_dir():
            return None, _fail(
                "failed", f"源工作区不存在，无法切回：{source}（快照仍保留，未归档）"
            )
        return source, None

    # —— 创建 ——

    @staticmethod
    async def _settle_mutation(
        action: Coroutine[Any, Any, dict[str, Any]],
    ) -> dict[str, Any]:
        operation = asyncio.create_task(action)
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            # 目录或会话路由变更可能已开始，先等登记收尾再释放写锁。
            await operation
            raise

    def active_for_session(self, session_id: str) -> dict[str, Any] | None:
        """返回某会话当前活动工作树的摘要（无则 None），供 UI 显示会话级 worktree。"""
        found = self._active_record_for(session_id)
        if found is None:
            return None
        snapshot_id, record = found
        return {
            "session_id": session_id,
            "snapshot_id": snapshot_id,
            "label": str(record.get("label") or ""),
            "path": str(record.get("path") or ""),
            "source_workspace": str(record.get("source_workspace") or ""),
            "status": str(record.get("status") or ""),
            "created_at": str(record.get("created_at") or ""),
            "current": self._is_current(Path(str(record.get("path") or ""))),
            **self._git_metadata(record),
        }

    def list_active(self) -> list[dict[str, Any]]:
        """列出所有会话的活动工作树，便于侧栏一次性标注。"""
        items = [
            self.active_for_session(str(record.get("session_id") or ""))
            for record in self._records.values()
            if record.get("status") == ACTIVE
        ]
        return [item for item in items if item is not None]

    async def create(
        self,
        *,
        session_id: str,
        label: str,
        reason: str,
        mode: str = "snapshot",
        base_ref: str = "",
        source_root: str | Path | None = None,
    ) -> dict[str, Any]:
        async with self._mutation_lock:
            return await self._create(
                session_id=session_id,
                label=label,
                reason=reason,
                mode=mode,
                base_ref=base_ref,
                source_root=source_root,
            )

    async def _create(
        self,
        *,
        session_id: str,
        label: str,
        reason: str,
        mode: str,
        base_ref: str,
        source_root: str | Path | None = None,
    ) -> dict[str, Any]:
        if not session_id:
            return _fail("invalid", "缺少会话标识，无法创建快照")
        existing = self._active_record_for(session_id)
        if existing is not None:
            active_id, _record = existing
            return _fail(
                "blocked",
                f"该会话已有活动快照 {active_id}，请先 discard 或 stat 后再创建（不覆盖现有快照）",
            )
        try:
            await self._store.read_meta(SessionId(session_id))
        except SessionError:
            return _fail("not_found", f"会话不存在：{session_id}")
        except (OSError, ValueError) as exc:
            return _fail("failed", f"读取会话失败：{exc}")
        source, failure = self._resolve_source_root(source_root)
        if source is None:
            return failure if failure is not None else _fail("failed", "无法解析工作区")
        if mode not in {"git", "snapshot"} or (base_ref and mode != "git"):
            return _fail("invalid", "无效的工作区模式或 Git 起点")
        if mode == "git" and self.is_internal_path(source):
            return _fail("blocked", "请回到原项目工作区再创建 Git 工作树")
        if self._route_blocker is not None and (blocked := self._route_blocker(session_id)):
            return _fail("blocked", blocked)

        safe_label = _sanitize_label(label)
        snapshot_id = self._new_snapshot_id()
        wrapper = self._worktrees_root / snapshot_id
        target = wrapper / safe_label
        stats: dict[str, int] = {}
        git: dict[str, str] = {}
        try:
            if mode == "git":
                branch = f"ua/{snapshot_id}"
                operation = asyncio.create_task(
                    asyncio.to_thread(create_git_worktree, source, target, branch, base_ref)
                )
                try:
                    commit = await asyncio.shield(operation)
                except asyncio.CancelledError:
                    # 线程里的 Git 不能由 asyncio 中止。等它落定再移走半成品，
                    # 不在取消路径切工作区，也不放开注册表的写锁。
                    with contextlib.suppress(OSError, GitWorktreeError):
                        await operation
                    await asyncio.to_thread(self._archive_created, source, target, git_mode=True)
                    raise
                git = {"mode": "git", "branch": branch, "base_commit": commit}
            else:
                stats = await asyncio.to_thread(self._copy_snapshot, source, target)
        except GitWorktreeError as exc:
            await asyncio.to_thread(self._archive_created, source, target, git_mode=True)
            return _fail("failed", f"无法创建 Git 工作树：{exc}")
        except _SnapshotLimitError as exc:
            await asyncio.to_thread(self._archive_path, wrapper, partial=True)
            return _fail("failed", str(exc))
        except (OSError, shutil.Error) as exc:
            await asyncio.to_thread(self._archive_created, source, target, git_mode=mode == "git")
            return _fail("failed", f"快照拷贝失败：{exc}")

        created_at = self._now().isoformat(timespec="seconds")
        record: dict[str, Any] = {
            "snapshot_id": snapshot_id,
            "session_id": session_id,
            "label": safe_label,
            "source_workspace": str(source),
            "path": str(target),
            "created_at": created_at,
            "status": ACTIVE,
            "reason": reason[:200],
            **git,
        }
        return await self._settle_mutation(
            self._register_and_route(record, stats, expect_source=source_root is None)
        )

    async def _register_and_route(
        self, record: dict[str, Any], stats: dict[str, int], *, expect_source: bool = True
    ) -> dict[str, Any]:
        snapshot_id = str(record["snapshot_id"])
        session_id = str(record["session_id"])
        target, source = self._record_paths(record)
        git = self._git_metadata(record)
        self._records[snapshot_id] = record
        try:
            await asyncio.to_thread(self._persist_registry)
        except OSError as exc:
            self._records.pop(snapshot_id, None)
            await asyncio.to_thread(self._archive_created, source, target, git_mode=bool(git))
            return _fail("failed", f"写入快照注册表失败：{exc}")

        try:
            if expect_source and self._safe_current_root() != source:
                raise RuntimeError("创建期间当前工作区已变化")
            if self._route_blocker is not None and (blocked := self._route_blocker(session_id)):
                raise RuntimeError(blocked)
            self._switch_workspace(target)
        except Exception as exc:
            # 路由失败：撤回登记并归档半成品，绝不留下指向未切过去目录的 active 记录。
            self._records.pop(snapshot_id, None)
            with contextlib.suppress(OSError):
                await asyncio.to_thread(self._persist_registry)
            await asyncio.to_thread(self._archive_created, source, target, git_mode=bool(git))
            return _fail("failed", f"切换到快照工作区失败：{exc}")

        try:
            await self._write_session_cwd(session_id, str(target))
        except Exception as exc:
            # meta 写失败：尽量切回源目录、撤回登记并归档，避免会话 cwd 与执行根错位。
            if self._is_current(target):
                with contextlib.suppress(Exception):
                    self._switch_workspace(source)
            self._records.pop(snapshot_id, None)
            with contextlib.suppress(OSError):
                await asyncio.to_thread(self._persist_registry)
            await asyncio.to_thread(self._archive_created, source, target, git_mode=bool(git))
            return _fail("failed", f"同步会话工作目录失败：{exc}")

        self._notify_routed(session_id, str(target))
        return {
            "ok": True,
            "snapshot_id": snapshot_id,
            "label": record["label"],
            "path": str(target),
            "source_workspace": str(source),
            "created_at": record["created_at"],
            "reason": record["reason"],
            **stats,
            **git,
        }

    # —— 对比 / 导出 ——

    async def stat(self, *, session_id: str, snapshot_id: str) -> dict[str, Any]:
        record, error = self._resolve_owned(session_id, snapshot_id)
        if record is None:
            return error if error is not None else _fail("not_found", f"快照不存在：{snapshot_id}")
        paths, failure = self._resolve_pair(record, "对比")
        if paths is None:
            return failure if failure is not None else _fail("failed", "快照路径不可用")
        snapshot, source = paths
        try:
            diff = await asyncio.to_thread(self._changes, record, source, snapshot)
        except (OSError, GitWorktreeError) as exc:
            return _fail("failed", f"对比快照失败：{exc}")
        added = diff["added"]
        deleted = diff["deleted"]
        modified = diff["modified"]
        truncated = any(len(items) > STAT_LIST_LIMIT for items in (added, deleted, modified))
        return {
            "ok": True,
            "snapshot_id": snapshot_id,
            "is_current": self._is_current(snapshot),
            "created_at": str(record.get("created_at") or ""),
            "source_workspace": str(source),
            "path": str(snapshot),
            "status": str(record.get("status") or ""),
            "added": added[:STAT_LIST_LIMIT],
            "deleted": deleted[:STAT_LIST_LIMIT],
            "modified": modified[:STAT_LIST_LIMIT],
            "added_total": len(added),
            "deleted_total": len(deleted),
            "modified_total": len(modified),
            "truncated": truncated,
            **self._git_metadata(record),
        }

    async def export(self, *, session_id: str, snapshot_id: str) -> dict[str, Any]:
        record, error = self._resolve_owned(session_id, snapshot_id)
        if record is None:
            return error if error is not None else _fail("not_found", f"快照不存在：{snapshot_id}")
        paths, failure = self._resolve_pair(record, "导出预览")
        if paths is None:
            return failure if failure is not None else _fail("failed", "快照路径不可用")
        snapshot, source = paths
        try:
            result = await asyncio.to_thread(self._build_export, source, snapshot, record=record)
        except (OSError, GitWorktreeError) as exc:
            return _fail("failed", f"生成补丁预览失败：{exc}")
        return {
            "ok": True,
            "snapshot_id": snapshot_id,
            "is_current": self._is_current(snapshot),
            "created_at": str(record.get("created_at") or ""),
            "source_workspace": str(source),
            "path": str(snapshot),
            "status": str(record.get("status") or ""),
            **self._git_metadata(record),
            **result,
        }

    # —— 丢弃（归档） ——

    async def discard(self, *, session_id: str, snapshot_id: str, reason: str) -> dict[str, Any]:
        async with self._mutation_lock:
            return await self._settle_mutation(
                self._discard(session_id=session_id, snapshot_id=snapshot_id, reason=reason)
            )

    async def _discard(self, *, session_id: str, snapshot_id: str, reason: str) -> dict[str, Any]:
        record, error = self._resolve_owned(session_id, snapshot_id)
        if record is None:
            return error if error is not None else _fail("not_found", f"快照不存在：{snapshot_id}")
        if record.get("status") != ACTIVE:
            return _fail("failed", f"快照已归档或不再活动：{snapshot_id}")
        if self._route_blocker is not None and (blocked := self._route_blocker(session_id)):
            return _fail("blocked", blocked)
        snapshot, source_root = self._record_paths(record)
        git = self._git_metadata(record)
        wrapper = self._worktrees_root / snapshot_id
        restored: str | None = None
        if self._is_current(snapshot):
            source, failure = self._restore_target(record)
            if source is None:
                return (
                    failure
                    if failure is not None
                    else _fail("failed", "源工作区不存在，无法切回（快照仍保留，未归档）")
                )
            try:
                self._switch_workspace(source)
            except Exception as exc:
                return _fail("failed", f"切回源工作区失败：{exc}（快照仍保留，未归档）")
            try:
                await self._write_session_cwd(session_id, str(source))
            except Exception as exc:
                with contextlib.suppress(Exception):
                    self._switch_workspace(snapshot)
                return _fail("failed", f"同步会话工作目录失败：{exc}（快照仍保留，未归档）")
            self._notify_routed(session_id, str(source))
            restored = str(source)

        try:
            archived = (
                await asyncio.to_thread(self._archive_git, source_root, snapshot)
                if git
                else await asyncio.to_thread(self._archive_path, wrapper)
            )
        except (OSError, GitWorktreeError) as exc:
            if (
                restored is not None
                and self._safe_current_root() == Path(restored)
                and (self._route_blocker is None or not self._route_blocker(session_id))
            ):
                with contextlib.suppress(Exception):
                    self._switch_workspace(snapshot)
                    await self._write_session_cwd(session_id, str(snapshot))
                    self._notify_routed(session_id, str(snapshot))
            return _fail("failed", f"归档快照目录失败：{exc}")
        record["status"] = DISCARDED
        record["discarded_at"] = self._now().isoformat(timespec="seconds")
        record["discard_reason"] = reason[:200]
        if archived is not None:
            record["archived_to"] = str(archived)
        try:
            await asyncio.to_thread(self._persist_registry)
        except OSError as exc:
            return _fail("failed", f"写入快照注册表失败：{exc}（快照目录已归档）")
        current = self._safe_current_root()
        return {
            "ok": True,
            "snapshot_id": snapshot_id,
            "archived_to": str(archived) if archived is not None else "",
            "restored_workspace": restored or "",
            "current_workspace": str(current) if current is not None else "",
            **git,
            "status": DISCARDED,
        }

    # —— 注册表 ——

    def _load_registry(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(self._registry_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        snapshots = raw.get("snapshots")
        if not isinstance(snapshots, dict):
            return {}
        records: dict[str, dict[str, Any]] = {}
        for snapshot_id, item in snapshots.items():
            if isinstance(snapshot_id, str) and isinstance(item, dict):
                records[snapshot_id] = {str(key): value for key, value in item.items()}
        return records

    def _persist_registry(self) -> None:
        self._worktrees_root.mkdir(parents=True, exist_ok=True)
        payload = {"snapshots": self._records}
        atomic_write_text(
            self._registry_path,
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
        )

    def _active_record_for(self, session_id: str) -> tuple[str, dict[str, Any]] | None:
        for snapshot_id, record in self._records.items():
            if record.get("session_id") == session_id and record.get("status") == ACTIVE:
                return snapshot_id, record
        return None

    def _resolve_owned(
        self, session_id: str, snapshot_id: str
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        record = self._records.get(snapshot_id)
        if record is None:
            return None, _fail("not_found", f"快照不存在：{snapshot_id}")
        if record.get("session_id") != session_id:
            return None, _fail("denied", "该快照不属于当前会话，不能操作")
        return record, None

    def _new_snapshot_id(self) -> str:
        while True:
            candidate = f"wt_{secrets.token_hex(4)}"
            if candidate not in self._records and not (self._worktrees_root / candidate).exists():
                return candidate

    # —— 拷贝 / 对比实现（在线程里跑）——

    def _excluded_roots(self) -> PathList:
        roots: PathList = []
        for candidate in (self._data_dir, self._worktrees_root):
            try:
                roots.append(candidate.expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                continue
        return roots

    @staticmethod
    def _iter_tree(
        root: Path,
        skip_roots: Sequence[Path],
        *,
        tolerate_scandir_error: bool = False,
    ) -> Iterator[tuple[Path, Path, int | None, str]]:
        """共享目录遍历：产出 `(entry_path, rel, size, skip_reason)`。

        `skip_reason` 非空表示应跳过，`size is None` 且无原因表示目录；仅普通文件带字节数。
        目录按 name 排序后入栈（LIFO），与既有拷贝/对比的深度优先顺序一致。
        """
        stack: list[Path] = [root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as iterator:
                    entries = sorted(iterator, key=lambda entry: entry.name)
            except OSError:
                if tolerate_scandir_error:
                    continue
                raise
            for entry in entries:
                entry_path = Path(entry.path)
                rel = entry_path.relative_to(root)
                if entry.name in IGNORED_NAMES:
                    yield entry_path, rel, None, "ignored"
                    continue
                try:
                    if entry.is_symlink():
                        yield entry_path, rel, None, "symlink"
                        continue
                    resolved = entry_path.resolve()
                except OSError:
                    yield entry_path, rel, None, "resolve_error"
                    continue
                if any(resolved == skip or resolved.is_relative_to(skip) for skip in skip_roots):
                    yield entry_path, rel, None, "excluded"
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry_path)
                    yield entry_path, rel, None, ""
                    continue
                if not entry.is_file(follow_symlinks=False):
                    yield entry_path, rel, None, "not_file"
                    continue
                try:
                    size = entry.stat(follow_symlinks=False).st_size
                except OSError:
                    yield entry_path, rel, None, "stat_error"
                    continue
                yield entry_path, rel, size, ""

    def _copy_snapshot(self, source: Path, target: Path) -> dict[str, int]:
        target.mkdir(parents=True, exist_ok=True)
        files = 0
        total_bytes = 0
        skipped = 0
        for entry_path, rel, size, skip_reason in self._iter_tree(source, self._excluded_roots()):
            if skip_reason:
                skipped += 1
                continue
            dst = target / rel
            if size is None:  # 目录：先建目标目录，再继续遍历其子项
                dst.mkdir(parents=True, exist_ok=True)
                continue
            files += 1
            total_bytes += size
            if files > MAX_FILES or total_bytes > MAX_TOTAL_BYTES:
                raise _SnapshotLimitError(
                    "工作区超过快照规模上限（文件 ≤ "
                    f"{MAX_FILES}、总大小 ≤ {MAX_TOTAL_BYTES // (1024 * 1024)} MiB）："
                    f"已扫描 {files} 个文件 / {total_bytes} 字节，已中止创建并归档半成品"
                )
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(entry_path, dst, follow_symlinks=False)
        return {"files": files, "bytes": total_bytes, "skipped": skipped}

    def _collect_files(self, root: Path, *, skip_roots: Sequence[Path] = ()) -> dict[str, int]:
        files: dict[str, int] = {}
        for _entry_path, rel, size, skip_reason in self._iter_tree(
            root, skip_roots, tolerate_scandir_error=True
        ):
            if skip_reason or size is None:
                continue
            files[rel.as_posix()] = size
        return files

    def _compare(self, source: Path, snapshot: Path) -> dict[str, StrList]:
        source_files = self._collect_files(source, skip_roots=self._excluded_roots())
        snapshot_files = self._collect_files(snapshot)
        added = sorted(rel for rel in snapshot_files if rel not in source_files)
        deleted = sorted(rel for rel in source_files if rel not in snapshot_files)
        modified: StrList = []
        for rel in sorted(set(source_files) & set(snapshot_files)):
            if source_files[rel] != snapshot_files[rel]:
                modified.append(rel)
                continue
            if _hash_file(source / rel) != _hash_file(snapshot / rel):
                modified.append(rel)
        return {"added": added, "deleted": deleted, "modified": modified}

    @staticmethod
    def _git_metadata(record: dict[str, Any]) -> dict[str, str]:
        if record.get("mode") != "git":
            return {}
        return {
            "mode": "git",
            "branch": str(record["branch"]),
            "base_commit": str(record["base_commit"]),
        }

    def _changes(self, record: dict[str, Any], source: Path, snapshot: Path) -> dict[str, StrList]:
        git = self._git_metadata(record)
        if git:
            return git_worktree_changes(snapshot, git["base_commit"])
        return self._compare(source, snapshot)

    @staticmethod
    def _read_text_for_diff(path: Path) -> tuple[str | None, str]:
        try:
            size = path.stat().st_size
        except OSError:
            return None, "unreadable"
        if size > MAX_DIFF_FILE_BYTES:
            return None, "too_large"
        try:
            raw = path.read_bytes()
        except OSError:
            return None, "unreadable"
        if b"\x00" in raw[:8192]:
            return None, "binary"
        try:
            return raw.decode("utf-8"), ""
        except UnicodeDecodeError:
            return None, "non_text"

    def _build_export(
        self, source: Path, snapshot: Path, *, record: dict[str, Any]
    ) -> dict[str, Any]:
        diff = self._changes(record, source, snapshot)
        git = self._git_metadata(record)
        added = diff["added"]
        deleted = diff["deleted"]
        modified = diff["modified"]
        has_before = set(modified + (deleted if git else []))
        has_after = set(added + modified)
        patch_parts: list[str] = []
        used = 0
        skipped: list[dict[str, str]] = []
        paths = [*added, *modified, *(deleted if git else [])]
        truncated = bool(git and len(paths) > MAX_GIT_PREVIEW_FILES)
        if truncated:
            paths = paths[:MAX_GIT_PREVIEW_FILES]
        for rel in paths:
            after = ""
            if rel in has_after:
                path = snapshot / rel
                if git and (
                    path.is_symlink() or not path.resolve().is_relative_to(snapshot.resolve())
                ):
                    skipped.append({"path": rel, "reason": "link"})
                    continue
                after_text, reason = self._read_text_for_diff(path)
                if after_text is None:
                    skipped.append({"path": rel, "reason": reason})
                    continue
                after = after_text
            before = ""
            if rel in has_before:
                before_text, source_reason = (
                    read_git_baseline(snapshot, git["base_commit"], rel, MAX_DIFF_FILE_BYTES)
                    if git
                    else self._read_text_for_diff(source / rel)
                )
                if before_text is None:
                    skipped.append({"path": rel, "reason": f"source_{source_reason}"})
                    continue
                before = before_text
            chunks = list(
                difflib.unified_diff(
                    before.splitlines(),
                    after.splitlines(),
                    fromfile="/dev/null" if git and rel not in has_before else f"a/{rel}",
                    tofile=f"b/{rel}" if rel in has_after else "/dev/null",
                    lineterm="",
                )
            )
            if not chunks:
                continue
            diff_text = "\n".join(chunks) + "\n"
            remaining = PATCH_MAX_CHARS - used
            if len(diff_text) > remaining:
                if remaining > 0:
                    patch_parts.append(diff_text[:remaining])
                    used += remaining
                truncated = True
                break
            patch_parts.append(diff_text)
            used += len(diff_text)
        lists_truncated = any(len(items) > STAT_LIST_LIMIT for items in (added, deleted, modified))
        return {
            "added": added[:STAT_LIST_LIMIT],
            "deleted": deleted[:STAT_LIST_LIMIT],
            "modified": modified[:STAT_LIST_LIMIT],
            "added_total": len(added),
            "deleted_total": len(deleted),
            "modified_total": len(modified),
            "patch": "".join(patch_parts),
            "truncated": truncated or lists_truncated,
            "skipped": skipped[:STAT_LIST_LIMIT],
        }

    # —— 归档 / 会话 / 钩子辅助 ——

    def _archive_path(self, path: Path, *, partial: bool = False) -> Path | None:
        """把目录 `rename` 进 `_trash/`（不物理删除）；源不存在返回 None。"""
        if not path.exists():
            return None
        candidate = self._archive_destination(path, partial=partial)
        path.rename(candidate)
        return candidate

    def _archive_destination(self, wrapper: Path, *, partial: bool = False) -> Path:
        trash = self._worktrees_root / TRASH_DIR
        trash.mkdir(parents=True, exist_ok=True)
        stamp = self._now().strftime("%Y%m%dT%H%M%S")
        suffix = "_partial" if partial else ""
        candidate = trash / f"{wrapper.name}_{stamp}{suffix}"
        counter = 1
        while candidate.exists():
            candidate = trash / f"{wrapper.name}_{stamp}{suffix}_{counter}"
            counter += 1
        return candidate

    def _archive_git(self, source: Path, target: Path, *, partial: bool = False) -> Path | None:
        if not target.exists():
            return None
        wrapper = self._archive_destination(target.parent, partial=partial)
        wrapper.mkdir()
        destination = wrapper / target.name
        try:
            move_git_worktree(source, target, destination)
        except GitWorktreeError:
            with contextlib.suppress(OSError):
                wrapper.rmdir()
            raise
        with contextlib.suppress(OSError):
            target.parent.rmdir()
        return destination

    def _archive_created(self, source: Path, target: Path, *, git_mode: bool) -> None:
        try:
            if git_mode and (target / ".git").is_file():
                self._archive_git(source, target, partial=True)
            else:
                self._archive_path(target.parent, partial=True)
        except (OSError, GitWorktreeError) as exc:
            _LOGGER.warning("无法归档创建失败的隔离目录 %s：%s", target, exc)

    async def _write_session_cwd(self, session_id: str, path: str) -> None:
        meta = await self._store.read_meta(SessionId(session_id))
        await self._store.update_meta(meta.model_copy(update={"cwd": path}))

    def _notify_routed(self, session_id: str, path: str) -> None:
        hook = self._on_routed
        if hook is None:
            return
        try:
            hook(session_id, path)
        except Exception as exc:  # 宿主钩子失败不影响路由本身（磁盘 meta 已更新）
            _LOGGER.warning("worktree routed hook failed (session=%s): %s", session_id, exc)

    def _safe_current_root(self) -> Path | None:
        try:
            return Path(self._current_root()).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return None

    def _is_current(self, snapshot: Path) -> bool:
        current = self._safe_current_root()
        if current is None:
            return False
        try:
            return current == snapshot.expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return False

    def _now(self) -> datetime:
        moment = self._clock()
        if moment.tzinfo is None:
            return moment.replace(tzinfo=UTC)
        return moment


__all__ = [
    "ACTIVE",
    "DEFAULT_LABEL",
    "DISCARDED",
    "IGNORED_NAMES",
    "LABEL_MAX_CHARS",
    "MAX_DIFF_FILE_BYTES",
    "MAX_FILES",
    "MAX_TOTAL_BYTES",
    "PATCH_MAX_CHARS",
    "REGISTRY_FILENAME",
    "STAT_LIST_LIMIT",
    "TRASH_DIR",
    "WORKTREES_DIRNAME",
    "WorktreeManager",
]
