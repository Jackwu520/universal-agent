"""`delete_path` 的执行层：清单解析、影响面枚举、删前快照、回收站/彻底删除双通道。

安全语义对齐「可恢复、可审阅、可拒绝、可验证」，但实现只用标准库：

1. **清单**：显式路径，禁 glob、禁坏条目、有上限；一条坏就整单拒，不产生半张卡。
2. **影响面**：目录树限深限量并标 `truncated`，合成 `risky`（任一命中转人工）。
3. **快照**：仅文件，备份到工作区**外**（避免快照自己被这次删除卷进去）。
4. **执行**：Windows 用 `ctypes` 调 `shell32.SHFileOperationW` 进系统回收站；
   `permanent` 才走硬删。非 Windows 对回收站通道 **fail-closed**，不退化成硬删。
   逐条独立，单条失败不中断其余，结果汇总。

不碰审批判定：审批仍由 `ToolExecutor` + `AuthorizationService` 的 R4 / always_confirm
链路完成；这里只产出给人看的影响面数据和真正落盘的删除动作。
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from universal_agent.model.types import JsonValue
from universal_agent.tool.execution.local import ExecError, Workspace

_GLOB_CHARS = ("*", "?")
# 风险路径：与竞品 isAutoWriteRisky 的语义等价（版本控制/运行数据/仓库守则/配置）。
# 命中不直接拒绝，而是转人工弹卡——用户看得见才谈得上「可审阅」。
_RISKY_NAMES = frozenset(
    {".git", ".ua", ".cadt", "AGENTS.md", "pyproject.toml", "config", "profiles"}
)
# 影响面枚举跳过版本控制 / 依赖 / 运行数据目录：与 `files.py::_SKIP_DIRS` 同口径，
# 避免把 node_modules 的几万个条目算进目录影响面而虚增 AI_DELETE_BULK_WARN 判定面。
_SKIP_TREE_NAMES = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        ".ua",
        ".cadt",
    }
)
_SNAPSHOT_MAX_BYTES = 64 * 1024 * 1024
_SUBAGENT_REJECTION = (
    "删除被拒绝：子代理没有审批通道，不能删除文件。"
    "请在最终结论中说明需要删除的路径，由主代理发起删除。"
)
_RECYCLE_UNAVAILABLE = "回收站删除仅支持 Windows 平台：当前系统没有可恢复的删除通道"
RECYCLE_WORDING = "移入系统回收站：可在系统回收站还原"
PERMANENT_WORDING = "彻底删除：不进回收站，不可恢复"


def channel_wording(permanent: bool) -> str:
    """卡面措辞的唯一来源；执行结果用同一组短语，杜绝卡面与实际通道分叉。"""
    return PERMANENT_WORDING if permanent else RECYCLE_WORDING


# SHFileOperationW 常量（Windows SDK shlobj.h）。
_FO_DELETE = 0x0003
_FOF_SILENT = 0x0004
_FOF_NOCONFIRMATION = 0x0010
_FOF_ALLOWUNDO = 0x0040
_FOF_NOERRORUI = 0x0400


@dataclass(frozen=True, slots=True)
class CollectResult:
    ok: bool
    raw_list: tuple[str, ...] = ()
    error: str = ""


@dataclass(slots=True)
class Impact:
    """单条删除目标的影响面。目录的 `size` 是树内文件字节合计（受树枚举上限约束）。"""

    is_dir: bool = False
    entries: int = 0
    truncated: bool = False
    size: int = 0

    def payload(self) -> dict[str, JsonValue]:
        return {
            "isDir": self.is_dir,
            "entries": self.entries,
            "truncated": self.truncated,
            "size": self.size,
        }


@dataclass(slots=True)
class DeleteEntry:
    raw: str
    rel_path: str
    path: Path | None
    impact: Impact
    out_of_workspace: bool = False
    risky_path: bool = False
    dirty: bool = False
    deny_reason: str = ""
    verdict: str = "allow"
    reasons: list[str] = field(default_factory=list)

    def payload(self) -> dict[str, JsonValue]:
        reasons: list[JsonValue] = list(self.reasons)
        return {
            "relPath": self.rel_path,
            "impact": self.impact.payload(),
            "outOfWorkspace": self.out_of_workspace,
            "riskyPath": self.risky_path,
            "dirty": self.dirty,
            "verdict": self.verdict,
            "reasons": reasons,
            "denyReason": self.deny_reason,
        }


@dataclass(slots=True)
class DeleteAssessment:
    """整单评估：`risky` 是转人工的总闸，`ask` 与 `denied` 决定整单走向。"""

    entries: list[DeleteEntry]
    risky: bool = False
    reasons: list[str] = field(default_factory=list)
    permanent: bool = False
    total_entries: int = 0
    total_size: int = 0
    any_truncated: bool = False

    @property
    def denied(self) -> str | None:
        for entry in self.entries:
            if entry.verdict == "deny":
                return f"{entry.rel_path}：{entry.deny_reason or '项目规则禁止删除'}"
        return None

    @property
    def ask(self) -> bool:
        """任一 ask 与 allow 混合也是整单一张卡：`ToolExecutor` 只发一次审批请求。"""
        return self.risky or any(entry.verdict == "ask" for entry in self.entries)

    @property
    def mixed(self) -> bool:
        return self.ask and any(entry.verdict == "allow" for entry in self.entries)

    def impact_payload(self) -> dict[str, JsonValue]:
        reasons: list[JsonValue] = list(self.reasons)
        return {
            "entriesCount": len(self.entries),
            "totalEntries": self.total_entries,
            "totalSize": self.total_size,
            "anyTruncated": self.any_truncated,
            "risky": self.risky,
            "permanent": self.permanent,
            "reasons": reasons,
        }

    @property
    def channel(self) -> str:
        return "permanent" if self.permanent else "recycle"

    def card_payload(self) -> dict[str, JsonValue]:
        """审批卡数据：逐条清单 + 影响面汇总 + permanent 标记；不含「记住」。

        `channel` / `wording` 由 `permanent` 直接派生，与实际执行通道同源。
        """
        entries: list[JsonValue] = [entry.payload() for entry in self.entries]
        return {
            "entries": entries,
            "impact": self.impact_payload(),
            "permanent": self.permanent,
            "risky": self.risky,
            "ask": self.ask,
            "denied": self.denied,
            "channel": self.channel,
            "wording": channel_wording(self.permanent),
        }

    @property
    def executable(self) -> list[DeleteEntry]:
        return [
            entry
            for entry in self.entries
            if entry.path is not None and not entry.verdict == "deny"
        ]


@dataclass(slots=True)
class DeleteResult:
    permanent: bool
    ok_count: int
    total: int
    failures: list[str] = field(default_factory=list)
    snapshots: list[dict[str, JsonValue]] = field(default_factory=list)

    @property
    def all_failed(self) -> bool:
        return self.total > 0 and len(self.failures) == self.total

    @property
    def channel(self) -> str:
        return "permanent" if self.permanent else "recycle"

    @property
    def wording(self) -> str:
        return channel_wording(self.permanent)

    def message(self) -> str:
        if self.permanent:
            head = (
                f"已彻底删除 {self.ok_count} 个条目"
                f"（不进回收站，不可恢复；清单共 {self.total} 条）。"
            )
        else:
            head = (
                f"已移入系统回收站 {self.ok_count} 个条目（清单共 {self.total} 条）。"
                "可在系统回收站还原。"
            )
        return head + (
            f"失败 {len(self.failures)} 条：" + "；".join(self.failures) if self.failures else ""
        )


class DeleteExecutor:
    """与 `LocalExecution` 共用同一个 `Workspace`（路径监狱），不另造一套解析。"""

    def __init__(
        self,
        workspace: Workspace,
        *,
        paths_limit: int = 20,
        bulk_warn: int = 40,
        size_ask: int = 256 * 1024 * 1024,
        tree_depth: int = 8,
        tree_entries_limit: int = 400,
        snapshot_root: str | Path | None = None,
        dirty_check: Callable[[Path], bool] | None = None,
        windows: bool | None = None,
    ) -> None:
        self._workspace = workspace
        self._paths_limit = paths_limit
        self._bulk_warn = bulk_warn
        self._size_ask = size_ask
        self._tree_depth = tree_depth
        self._tree_entries_limit = tree_entries_limit
        self._snapshot_root = snapshot_root
        self._dirty_check = dirty_check
        self._windows = sys.platform == "win32" if windows is None else windows

    @property
    def workspace(self) -> Workspace:
        return self._workspace

    @property
    def windows(self) -> bool:
        return self._windows

    # —— 清单 ——

    def collect_targets(self, arguments: Mapping[str, Any]) -> CollectResult:
        """单 `path` / `paths` 数组；禁 glob、超限或坏条目整单拒。

        入参形状兜底与竞品 `collectDeleteTargets` 一致：谁是数组用谁，别把数组
        String 化成垃圾路径；`paths` 优先，`path` 回退。
        """
        raw_paths = arguments.get("paths")
        raw_path = arguments.get("path")
        array_in: Sequence[Any] | None = None
        if isinstance(raw_paths, (list, tuple)) and raw_paths:
            array_in = list(raw_paths)
        elif isinstance(raw_paths, str) and raw_paths.strip():
            array_in = [raw_paths]
        elif isinstance(raw_path, (list, tuple)) and raw_path:
            array_in = list(raw_path)
        single = raw_path if isinstance(raw_path, str) and raw_path != "" else ""
        items: list[Any] = list(array_in) if array_in is not None else ([single] if single else [])
        if not items:
            return CollectResult(
                False,
                error=f"delete_path 需要提供 path（单条）或 paths（数组，一次最多 {self._paths_limit} 条）",
            )
        if len(items) > self._paths_limit:
            return CollectResult(
                False,
                error=(
                    f"一次最多删除 {self._paths_limit} 个条目（收到 {len(items)} 条）："
                    "请分批发起，每批一张审批卡。"
                ),
            )
        bad: list[str] = []
        raw_list: list[str] = []
        for item in items:
            text = str(item if isinstance(item, (str, int, float)) else "").strip()
            if not text:
                bad.append("（空路径）")
                continue
            if any(char in text for char in _GLOB_CHARS):
                bad.append(text)
                continue
            raw_list.append(text)
        if bad:
            prefix = f"，清单共 {len(items)} 条" if array_in is not None else ""
            return CollectResult(
                False,
                error=(
                    "delete_path 不支持通配符、空路径或非字符串条目（一次只能删明确列出的条目"
                    + prefix
                    + "）："
                    + "、".join(bad)
                    + "。要删一类文件请先用 glob 查出具体路径，再显式传入 paths。"
                ),
            )
        return CollectResult(True, tuple(raw_list))

    # —— 影响面 ——

    def inspect(self, raw_list: Sequence[str]) -> list[DeleteEntry]:
        """逐条解析 + 存在性 + 影响面。`Workspace.resolve` 越界即标 outOfWorkspace/deny。"""
        entries: list[DeleteEntry] = []
        root = self._workspace.root
        for raw in raw_list:
            rel = str(raw).replace("\\", "/")
            try:
                path: Path | None = self._workspace.resolve(raw)
            except ExecError as exc:
                # UA 没有 out_of_workspace 概念：越界由 resolve 抛错表达。
                # 同时置 risky（转人工）与 deny（整单拒），比竞品只弹卡更严。
                entries.append(
                    DeleteEntry(
                        raw=raw,
                        rel_path=rel,
                        path=None,
                        impact=Impact(),
                        out_of_workspace=True,
                        deny_reason=f"路径越界（{exc.code}）：{raw}",
                        verdict="deny",
                        reasons=["越界"],
                    )
                )
                continue
            assert path is not None
            exists = path.exists()
            is_dir = path.is_dir()
            impact = Impact(is_dir=is_dir)
            deny = ""
            if not exists:
                deny = "路径不存在或不可访问，请先用 read_file / glob 确认清单里的每一条路径"
            elif path == root:
                deny = "不能删除工作区根目录"
            elif is_dir:
                count, truncated = self._tree(path)
                # 与竞品 applyDelete 同口径：目录的 impact.size 恒为 0，
                # totalSize 只由非目录条目贡献，AI_DELETE_SIZE_ASK 判定面才不会漂移。
                impact = Impact(is_dir=True, entries=count, truncated=truncated, size=0)
            else:
                try:
                    impact = Impact(size=path.stat().st_size)
                except OSError:
                    deny = "无法读取文件大小"
            try:
                display = self._workspace.display(path)
            except ValueError:  # pragma: no cover - resolve 已保证在根内
                display = rel
            parts = {part.lower() for part in Path(display).parts}
            risky_path = bool(parts.intersection({name.lower() for name in _RISKY_NAMES}))
            dirty = False
            if self._dirty_check is not None and exists:
                try:
                    dirty = bool(self._dirty_check(path))
                except Exception:
                    dirty = True  # 探测失败按「未知=脏」保守转人工
            reasons: list[str] = []
            if risky_path:
                reasons.append("风险路径")
            if dirty:
                reasons.append("脏文件")
            if impact.truncated:
                reasons.append("目录树枚举截断")
            entries.append(
                DeleteEntry(
                    raw=raw,
                    rel_path=display,
                    path=path,
                    impact=impact,
                    risky_path=risky_path,
                    dirty=dirty,
                    deny_reason=deny,
                    verdict="deny" if deny else ("ask" if reasons else "allow"),
                    reasons=reasons,
                )
            )
        return entries

    def _tree(self, path: Path) -> tuple[int, bool]:
        """限深限量的目录树枚举；超界即标 truncated，绝不无限递归。

        跳过版本控制 / 依赖 / 运行数据目录（`.git` / `node_modules` 等）；跳过是
        口径不是截断，因此不因此置 `truncated`。只数条目，不累计字节。
        """
        total = 0
        truncated = False
        queue: deque[tuple[Path, int]] = deque([(path, 0)])
        while queue:
            current, depth = queue.popleft()
            try:
                children = sorted(current.iterdir(), key=lambda item: item.name)
            except OSError:
                truncated = True
                continue
            for child in children:
                try:
                    is_dir = child.is_dir() and not child.is_symlink()
                except OSError:
                    truncated = True
                    continue
                if is_dir and child.name.lower() in {name.lower() for name in _SKIP_TREE_NAMES}:
                    continue
                if total >= self._tree_entries_limit:
                    return total, True
                total += 1
                if is_dir:
                    if depth + 1 >= self._tree_depth:
                        truncated = True
                    else:
                        queue.append((child, depth + 1))
        return total, truncated

    def assess(self, arguments: Mapping[str, Any], *, permanent: bool = False) -> DeleteAssessment:
        """清单 → 逐条影响面 → `risky` 合成 → 逐条判定 → 整单结论。"""
        collected = self.collect_targets(arguments)
        entries = self.inspect(collected.raw_list) if collected.ok else []
        total_entries = sum(entry.impact.entries if entry.impact.is_dir else 1 for entry in entries)
        # 与竞品 applyDelete 一致：totalSize 只计非目录条目（目录树内字节不并入）。
        total_size = sum(entry.impact.size for entry in entries if not entry.impact.is_dir)
        any_truncated = any(entry.impact.truncated for entry in entries)
        reasons: list[str] = []
        if any(entry.out_of_workspace for entry in entries):
            reasons.append("越界")
        if any(entry.risky_path for entry in entries):
            reasons.append("风险路径")
        if any(entry.dirty for entry in entries):
            reasons.append("脏文件")
        if total_entries > self._bulk_warn:
            reasons.append("超批量")
        if any_truncated:
            reasons.append("截断")
        if total_size >= self._size_ask:
            reasons.append("超体积")
        if permanent:
            reasons.append("permanent")
        risky = bool(reasons)
        assessment = DeleteAssessment(
            entries=entries,
            risky=risky,
            reasons=reasons,
            permanent=permanent,
            total_entries=total_entries,
            total_size=total_size,
            any_truncated=any_truncated,
        )
        if not collected.ok:
            # 坏清单没有任何条目可判，用一条显式 deny 承载整单拒绝原因。
            assessment.entries = [
                DeleteEntry(
                    raw="",
                    rel_path="（整单）",
                    path=None,
                    impact=Impact(),
                    deny_reason=collected.error,
                    verdict="deny",
                    reasons=["坏清单"],
                )
            ]
            assessment.reasons.append("坏清单")
        return assessment

    # —— 删前快照 ——

    def snapshot(self, entries: Sequence[DeleteEntry]) -> list[dict[str, JsonValue]]:
        """仅文件：删前把内容备份到工作区外，供人工恢复；目录靠回收站兜底。"""
        files = [
            entry
            for entry in entries
            if entry.path is not None
            and not entry.impact.is_dir
            and entry.path.is_file()
            and entry.impact.size <= _SNAPSHOT_MAX_BYTES
        ]
        if not files:
            return []
        root = (
            Path(self._snapshot_root)
            if self._snapshot_root
            else Path(tempfile.mkdtemp(prefix="ua-delete-snapshot-"))
        )
        root = root.expanduser().resolve()
        if root.is_relative_to(self._workspace.root):
            raise ExecError(f"snapshot root must be outside the workspace: {root}")
        root.mkdir(parents=True, exist_ok=True)
        out: list[dict[str, JsonValue]] = []
        for index, entry in enumerate(files):
            assert entry.path is not None
            target = root / f"{index:03d}-{entry.path.name}"
            try:
                shutil.copy2(entry.path, target)
                out.append({"relPath": entry.rel_path, "backup": str(target)})
            except OSError:
                continue  # 快照失败不阻断删除，但结果里不会谎称已备份
        return out

    # —— 执行 ——

    def execute(self, entries: Sequence[DeleteEntry], *, permanent: bool = False) -> DeleteResult:
        """逐条独立：单条失败不中断其余，结果汇总。"""
        targets = [entry for entry in entries if entry.path is not None and entry.verdict != "deny"]
        failures: list[str] = []
        if not permanent and not self._windows:
            # fail-closed：非 Windows 没有系统回收站，绝不退化成硬删。
            return DeleteResult(
                permanent=False,
                ok_count=0,
                total=len(targets),
                failures=[f"{entry.rel_path}：{_RECYCLE_UNAVAILABLE}" for entry in targets],
            )
        for entry in targets:
            assert entry.path is not None
            try:
                if permanent:
                    self._permanent(entry.path, entry.impact.is_dir)
                elif self._windows:
                    self._recycle_windows(entry.path)
                else:  # pragma: no cover - 上面的 fail-closed 已返回
                    raise OSError(_RECYCLE_UNAVAILABLE)
            except Exception as exc:
                failures.append(f"{entry.rel_path}：{exc}")
        return DeleteResult(
            permanent=permanent,
            ok_count=len(targets) - len(failures),
            total=len(targets),
            failures=failures,
        )

    @staticmethod
    def _permanent(path: Path, is_dir: bool) -> None:
        if is_dir:
            shutil.rmtree(path)
        else:
            path.unlink()

    @staticmethod
    def _recycle_windows(path: Path) -> None:
        """Windows 标准库 ctypes 调 SHFileOperationW；FOF_ALLOWUNDO 保证可恢复。"""
        import ctypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [
                ("hwnd", ctypes.c_void_p),
                ("wFunc", ctypes.c_uint),
                ("pFrom", ctypes.c_wchar_p),
                ("pTo", ctypes.c_wchar_p),
                ("fFlags", ctypes.c_uint16),
                ("fAnyOperationsAborted", ctypes.c_int),
                ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", ctypes.c_wchar_p),
            ]

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.SHFileOperationW.argtypes = [ctypes.POINTER(SHFILEOPSTRUCTW)]
        shell32.SHFileOperationW.restype = ctypes.c_int
        op = SHFILEOPSTRUCTW()
        op.hwnd = None
        op.wFunc = _FO_DELETE
        # pFrom 必须是双 NULL 结尾的多字符串（ctypes 再补一个结尾 NULL）。
        op.pFrom = f"{path}\0\0"
        op.pTo = None
        op.fFlags = _FOF_SILENT | _FOF_NOCONFIRMATION | _FOF_ALLOWUNDO | _FOF_NOERRORUI
        code = shell32.SHFileOperationW(ctypes.byref(op))
        if code != 0 or op.fAnyOperationsAborted:
            raise OSError(
                f"SHFileOperationW failed (code={code}, aborted={op.fAnyOperationsAborted})"
            )


def delete_approval_channel_rejection(ctx: Any) -> str | None:
    """子代理/无审批通道的确定性拒绝（不改 `ToolExecutor` 的审批判定逻辑）。

    `ToolContext` 不承载权限档位，删除工具也不该去猜注册表或策略。装配层若在
    `ctx.meta` / `ctx.services` 声明子代理身份或明确无审批通道，这里立即拒绝；
    常规主代理上下文没有这些标记，仍走既有 R4 + always_confirm 审批链。
    """
    meta: Mapping[str, Any] = getattr(ctx, "meta", None) or {}
    services: Mapping[str, Any] = getattr(ctx, "services", None) or {}
    markers = (
        meta.get("subagent"),
        meta.get("parent_session_id"),
        services.get("subagent"),
        services.get("parent_session_id"),
    )
    if any(marker is True or (isinstance(marker, str) and bool(marker)) for marker in markers):
        return _SUBAGENT_REJECTION
    if meta.get("approval_channel") is False or services.get("approval_channel") is False:
        return _SUBAGENT_REJECTION
    return None


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"  # pragma: no cover


__all__ = [
    "PERMANENT_WORDING",
    "RECYCLE_WORDING",
    "CollectResult",
    "DeleteAssessment",
    "DeleteEntry",
    "DeleteExecutor",
    "DeleteResult",
    "Impact",
    "channel_wording",
    "delete_approval_channel_rejection",
    "format_size",
]
