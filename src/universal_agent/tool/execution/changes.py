"""变更台账与统一 diff。

每次 `write_file` / `edit_file` / `revert_change` 落盘前，把被覆盖的原始字节备份到
**工作区之外**的台账目录（产品层传 `data_dir/changes`，测试可自选临时目录），并写一份
`meta.json` 记录 `change_id`、相对路径、是否原本存在、前后指纹与工具名。回滚时按
`change_id` 找回原字节写回，或删除当初新建的文件。

`propose_patch` 也复用同一份台账，但只写 `after.bin` 并记 `status=pending`，**不碰工作区**；
审阅后 `apply_pending` 才落盘并把状态改成 `applied`，丢弃则改成 `discarded`。
状态闭集：`pending | applied | discarded | reverted`；旧版 `meta.json` 没有 `status`
键，读取时按 `applied` 处理。

为什么放在工作区外：放进工作区会被 `grep`/`glob` 扫到，也会被 `delete_path` 或模型自己
删掉——备份必须活在工作区监狱碰不到的地方。越界约束与 `DeleteExecutor.snapshot` 相同：
根目录既不能在工作区内，也不能是工作区的祖先。

`unified_diff_text` 与台账放在同一模块：两者都是"写前/写后"的事实，前端变更卡读的
`diff` 字段就来自这里，口径只维护一份。

`apply_pending` / `revert_record` / `revert_session_changes` 是**唯一**的写盘与状态流转
实现：工具与 HTTP 接口都调用它们，避免出现两套语义不一致的"应用/回滚"。
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import logging
import re
import tempfile
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from universal_agent.kernel.errors import ErrorCode
from universal_agent.kernel.fs import (
    FileChangedDuringWrite,
    atomic_write_bytes,
    atomic_write_text,
)
from universal_agent.model.types import JsonValue
from universal_agent.tool.execution.local import (
    ExecError,
    Workspace,
    atomic_write_bytes_async,
)

# 上下文行数：与常见 diff 工具一致，3 行足够看清改动落在哪段代码里。
DIFF_CONTEXT = 3
# diff 字段上限：工具结果会落盘到 tool/result 事件，不能让一次重排把日志撑爆。
DIFF_MAX_CHARS = 20_000
# 单文件备份上限：超大文件不做快照（如实标记 backup=false，回滚时拒绝而不是悄悄跳过）。
MAX_BACKUP_BYTES = 20 * 1024 * 1024
_CHANGE_ID = re.compile(r"^chg_[0-9a-f]{12}$")

# 变更记录状态闭集：待审阅 / 已应用 / 已丢弃（未落盘的提议被放弃）/ 已撤销（落盘后被回滚）。
PENDING = "pending"
INTENT = "intent"  # 写前备份已落盘，目标替换待确认（进程中断后由 reconcile_intents 核实）
APPLIED = "applied"
DISCARDED = "discarded"
REVERTED = "reverted"
FAILED = "failed"  # 替换失败或中断核实后确认未落盘，不可撤销
CHANGE_STATUSES = frozenset({PENDING, INTENT, APPLIED, DISCARDED, REVERTED, FAILED})
# 变更归属校验失败的错误码（API 层映射 409，不触碰目标文件）。
WORKSPACE_OWNERSHIP_MISMATCH = "WORKSPACE_OWNERSHIP_MISMATCH"
WORKSPACE_OWNERSHIP_UNKNOWN = "WORKSPACE_OWNERSHIP_UNKNOWN"


class ChangeError(Exception):
    """变更应用/回滚的领域错误：携带错误码（复用 kernel ErrorCode 字符串）与可选结构化载荷。"""

    def __init__(
        self, code: str, message: str, *, value: dict[str, JsonValue] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.value = value


class ObservationSink(Protocol):
    """观察守卫需要的最小接口（回滚成功后恢复版本指纹，供后续编辑继续通过守卫）。"""

    def record(
        self, session_id: str, path: str, sha256: str, *, workspace_root: str = ""
    ) -> None: ...

    def forget(self, session_id: str, path: str, *, workspace_root: str = "") -> None: ...


def unified_diff_text(before: str | None, after: str, *, path: str) -> tuple[str, bool]:
    """生成 `a/path -> b/path` 的 unified diff；返回 (文本, 是否被截断)。

    `before is None` 表示新建文件（fromfile 为 `/dev/null`）。无变化返回空串。
    """
    before_lines = [] if before is None else before.splitlines(keepends=True)
    after_lines = after.splitlines(keepends=True)
    chunks = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile="/dev/null" if before is None else f"a/{path}",
            tofile=f"b/{path}",
            n=DIFF_CONTEXT,
        )
    )
    if not chunks:
        return "", False
    text = "".join(line if line.endswith("\n") else f"{line}\n" for line in chunks)
    truncated = len(text) > DIFF_MAX_CHARS
    return text[:DIFF_MAX_CHARS], truncated


def sha256_hex(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def plan_text_replacement(
    text: str,
    *,
    old_string: str,
    new_string: str,
    replace_all: bool,
    path: str,
) -> tuple[str, bytes, int] | str:
    """校验 old_string 的匹配次数并计算替换结果（`edit_file` 与 `propose_patch` 共用）。

    匹配不合法时返回错误提示字符串；合法时返回
    `(替换后文本, UTF-8 字节, 实际替换次数)`。
    """
    count = text.count(old_string)
    if count == 0:
        return f"old_string not found in {path}"
    if count > 1 and not replace_all:
        return (
            f"old_string matches {count} times in {path}; add more context or set replace_all=true"
        )
    updated = text.replace(old_string, new_string, -1 if replace_all else 1)
    return updated, updated.encode("utf-8"), count if replace_all else 1


@dataclass(frozen=True)
class ChangeRecord:
    """一次已登记变更的元数据（不包含备份字节本身）。"""

    id: str
    path: str
    existed: bool
    backup: bool
    sha_before: str | None
    sha_after: str | None
    tool: str
    session_id: str
    created_at: str
    bytes_before: int
    bytes_after: int
    # 变更发生时的执行根（规范化绝对路径）。旧版 meta.json 无此键，默认为 None，
    # 此时应用/撤销一律拒绝自动执行，绝不按当前工作区猜测归属。
    workspace_root: str | None = None
    # 旧版 meta.json 没有该键：默认按已应用处理，保持向后兼容。
    status: str = APPLIED

    def to_json(self) -> dict[str, object]:
        return asdict(self)


class ChangeJournal:
    """工作区外的变更备份台账。`root=None` 时在首次记录时惰性创建临时目录。"""

    def __init__(self, root: str | Path | None = None, *, workspace: Workspace) -> None:
        self._root = Path(root).expanduser().resolve() if root is not None else None
        self._workspace = workspace

    @property
    def root(self) -> Path | None:
        return self._root

    def _ensure_root(self) -> Path:
        if self._root is None:
            self._root = Path(tempfile.mkdtemp(prefix="ua-changes-")).resolve()
        root = self._root
        workspace_root = self._workspace.root
        # 双向检查：台账既不能在工作区里面，也不能是工作区的祖先目录——
        # 后者会把备份写进包含工作区的目录树里，同样不算"工作区之外"。
        if root.is_relative_to(workspace_root) or workspace_root.is_relative_to(root):
            raise ExecError(f"change journal root must be outside the workspace: {root}")
        root.mkdir(parents=True, exist_ok=True)
        return root

    def ensure_root(self) -> Path:
        """校验并创建台账根目录（写盘前预检：台账不可用时先失败，不触碰目标文件）。"""
        return self._ensure_root()

    def _write_meta(self, folder: Path, record: ChangeRecord) -> None:
        """原子写 meta.json：先写同目录临时文件再 replace，读侧不会看到半截 JSON。"""
        payload = json.dumps(record.to_json(), ensure_ascii=False, indent=2)
        atomic_write_text(folder / "meta.json", payload)

    def _create(
        self,
        *,
        path: str,
        existed: bool,
        before: bytes | None,
        sha_before: str | None,
        sha_after: str | None,
        tool: str,
        session_id: str,
        after_size: int = 0,
        status: str,
    ) -> ChangeRecord:
        """先原子落盘写前备份与 meta，再返回记录；失败向上抛，调用方不得继续替换目标。"""
        root = self._ensure_root()
        change_id = f"chg_{uuid4().hex[:12]}"
        folder = root / change_id
        folder.mkdir(parents=True, exist_ok=False)
        backup = existed and before is not None and len(before) <= MAX_BACKUP_BYTES
        if backup and before is not None:
            atomic_write_bytes(folder / "before.bin", before)
        record = ChangeRecord(
            id=change_id,
            path=path,
            existed=existed,
            backup=backup,
            sha_before=sha_before,
            sha_after=sha_after,
            tool=tool,
            session_id=session_id,
            created_at=datetime.now(UTC).isoformat(),
            bytes_before=len(before) if before is not None else 0,
            bytes_after=after_size,
            workspace_root=str(self._workspace.root),
            status=status,
        )
        self._write_meta(folder, record)
        return record

    def record(
        self,
        *,
        path: str,
        existed: bool,
        before: bytes | None,
        sha_before: str | None,
        sha_after: str | None,
        tool: str,
        session_id: str,
        after_size: int = 0,
    ) -> ChangeRecord:
        """登记一次已应用变更（兼容既有调用方；工具写入流程改用 record_intent）。"""
        return self._create(
            path=path,
            existed=existed,
            before=before,
            sha_before=sha_before,
            sha_after=sha_after,
            tool=tool,
            session_id=session_id,
            after_size=after_size,
            status=APPLIED,
        )

    def record_intent(
        self,
        *,
        path: str,
        existed: bool,
        before: bytes | None,
        sha_before: str | None,
        sha_after: str | None,
        tool: str,
        session_id: str,
        after_size: int = 0,
    ) -> ChangeRecord:
        """在替换目标文件**之前**落盘写前备份与待确认记录（P0-05）。

        调用方随后替换目标并 `set_status(id, APPLIED)`；替换失败或进程中断时由
        `reconcile_intents` 按磁盘真实状态核实，确保任何落盘变更都有可恢复备份。
        """
        return self._create(
            path=path,
            existed=existed,
            before=before,
            sha_before=sha_before,
            sha_after=sha_after,
            tool=tool,
            session_id=session_id,
            after_size=after_size,
            status=INTENT,
        )

    def record_pending(
        self,
        path: str,
        existed: bool,
        before: bytes | None,
        after: bytes,
        sha_before: str | None,
        sha_after: str | None,
        tool: str,
        session_id: str,
    ) -> ChangeRecord:
        """登记一次**待审阅**的变更提议：只写台账（before.bin + after.bin），绝不碰工作区。"""
        root = self._ensure_root()
        change_id = f"chg_{uuid4().hex[:12]}"
        folder = root / change_id
        folder.mkdir(parents=True, exist_ok=False)
        backup = existed and before is not None and len(before) <= MAX_BACKUP_BYTES
        if backup and before is not None:
            atomic_write_bytes(folder / "before.bin", before)
        atomic_write_bytes(folder / "after.bin", after)
        record = ChangeRecord(
            id=change_id,
            path=path,
            existed=existed,
            backup=backup,
            sha_before=sha_before,
            sha_after=sha_after,
            tool=tool,
            session_id=session_id,
            created_at=datetime.now(UTC).isoformat(),
            bytes_before=len(before) if before is not None else 0,
            bytes_after=len(after),
            workspace_root=str(self._workspace.root),
            status=PENDING,
        )
        self._write_meta(folder, record)
        return record

    def get(self, change_id: str) -> ChangeRecord | None:
        """按 id 读记录；id 不合法或不存在返回 None（绝不拿模型参数直接拼路径）。"""
        if not _CHANGE_ID.fullmatch(change_id):
            return None
        if self._root is None or not self._root.is_dir():
            return None
        meta_path = self._root / change_id / "meta.json"
        try:
            payload = json.loads(meta_path.read_text(encoding="utf-8"))
            return ChangeRecord(**payload)
        except (OSError, ValueError, TypeError):
            return None

    def backup_bytes(self, record: ChangeRecord) -> bytes | None:
        """读取某条记录的写前备份；没有备份返回 None。"""
        if not record.backup or self._root is None or not _CHANGE_ID.fullmatch(record.id):
            return None
        try:
            return (self._root / record.id / "before.bin").read_bytes()
        except OSError:
            return None

    def proposed_bytes(self, record: ChangeRecord) -> bytes | None:
        """读取某条待审阅提议的目标内容（after.bin）；缺失返回 None。"""
        if self._root is None or not _CHANGE_ID.fullmatch(record.id):
            return None
        try:
            return (self._root / record.id / "after.bin").read_bytes()
        except OSError:
            return None

    def set_status(self, change_id: str, status: str) -> ChangeRecord:
        """原子重写某条记录的状态；id/状态非法或记录不存在抛 ChangeError。"""
        if status not in CHANGE_STATUSES:
            raise ChangeError(
                str(ErrorCode.TOOL_INVALID_ARGUMENTS), f"invalid change status: {status}"
            )
        record = self.get(change_id)
        if record is None or self._root is None:
            raise ChangeError(
                str(ErrorCode.TOOL_INVALID_ARGUMENTS), f"change not found: {change_id}"
            )
        updated = replace(record, status=status)
        try:
            self._write_meta(self._root / change_id, updated)
        except OSError as exc:
            raise ChangeError(
                str(ErrorCode.TOOL_FAILED), f"failed to update change {change_id}: {exc}"
            ) from exc
        return updated

    def list_records(
        self, session_id: str | None = None, *, include_internal: bool = False
    ) -> list[ChangeRecord]:
        """扫描合法 `chg_` 目录，按 `created_at` 降序返回（默认隐藏 intent/failed 内部记录）。"""
        root = self._root
        if root is None or not root.is_dir():
            return []
        try:
            entries = list(root.iterdir())
        except OSError:
            return []
        records: list[ChangeRecord] = []
        for entry in entries:
            if not entry.is_dir() or not _CHANGE_ID.fullmatch(entry.name):
                continue
            record = self.get(entry.name)
            if record is None:
                continue
            if session_id is not None and record.session_id != session_id:
                continue
            if not include_internal and record.status in (INTENT, FAILED):
                continue
            records.append(record)
        records.sort(key=lambda item: (item.created_at, item.id), reverse=True)
        return records


def _not_in_session(record: ChangeRecord) -> ChangeError:
    # 不区分"不存在"与"属于别的会话"：避免调用方借错误信息探测其它会话的变更。
    return ChangeError(
        str(ErrorCode.TOOL_INVALID_ARGUMENTS),
        f"change not found: {record.id}",
        value={"change_id": record.id},
    )


def _assert_ownership(workspace: Workspace, record: ChangeRecord) -> None:
    """应用/撤销前确认变更归属；归属不明或不属于当前执行根时拒绝自动执行。

    先于 `workspace.resolve()` 与任何读盘/写盘调用，确保跨项目撤销绝不触碰 B 的文件。
    """
    current = workspace.root.resolve()
    if record.workspace_root is None:
        raise ChangeError(
            WORKSPACE_OWNERSHIP_UNKNOWN,
            f"change {record.id} has no recorded workspace; refusing automatic apply/revert",
            value={"change_id": record.id, "current_workspace": str(current)},
        )
    origin = Path(record.workspace_root).expanduser().resolve()
    if origin != current:
        raise ChangeError(
            WORKSPACE_OWNERSHIP_MISMATCH,
            f"change {record.id} belongs to workspace {origin}, not {current}; "
            "switch back to the original workspace before reverting",
            value={
                "change_id": record.id,
                "workspace_root": str(origin),
                "current_workspace": str(current),
            },
        )


async def _atomic_write_target(
    target: Path,
    data: bytes,
    *,
    change_id: str,
    rel: str,
    expected_sha256: str | None = None,
    expect_absent: bool = False,
) -> None:
    """把变更字节原子写回工作区目标；失败转 `ChangeError` 且不改目标。

    - 取消安全：提交替换在事件循环内同步完成，与随后调用方的台账/观察状态更新
      之间没有 await，不会出现"协程已取消但后台线程完成了替换"的不一致（R2）。
    - 提交前复核目标版本（`expected_sha256` / `expect_absent`）：若在读取校验与
      实际替换之间被其他写入者修改，抛 `ChangeError(FS_STALE_VERSION)` 不覆盖。
    - 其他写入失败转 `ChangeError(TOOL_FAILED)`；临时文件由 kernel 原语负责清理。
    """
    try:
        await atomic_write_bytes_async(
            target,
            data,
            expected_sha256=expected_sha256,
            expect_absent=expect_absent,
        )
    except FileChangedDuringWrite as exc:
        raise ChangeError(
            str(ErrorCode.FS_STALE_VERSION),
            f"{rel} changed while writing change {change_id}: {exc}; nothing was overwritten",
            value={"change_id": change_id, "path": rel},
        ) from exc
    except OSError as exc:
        raise ChangeError(
            str(ErrorCode.TOOL_FAILED),
            f"failed to write {rel} for change {change_id}: {exc}; original file left unchanged",
            value={"change_id": change_id, "path": rel},
        ) from exc


async def apply_pending(
    workspace: Workspace,
    journal: ChangeJournal,
    record: ChangeRecord,
    *,
    session_id: str,
) -> dict[str, JsonValue]:
    """应用一条 pending 提议：校验目标文件仍等于提议时的版本后写入 proposed 字节。

    - 仅 `pending` 可应用；其它状态抛 `ChangeError(TOOL_FAILED)`(API 映射 409)。
    - 当前文件 sha256 != `record.sha_before` 时抛 `ChangeError(FS_STALE_VERSION)`，不落盘。
    - 成功后把记录置为 `applied`（原记录本身即成为已应用变更，可再被 revert_record 回滚）。
    """
    if record.session_id != session_id:
        raise _not_in_session(record)
    _assert_ownership(workspace, record)
    if record.status != PENDING:
        raise ChangeError(
            str(ErrorCode.TOOL_FAILED),
            f"change {record.id} is not pending (status={record.status})",
            value={"change_id": record.id, "status": record.status},
        )
    after = journal.proposed_bytes(record)
    if after is None:
        raise ChangeError(
            str(ErrorCode.TOOL_FAILED),
            f"proposed content for change {record.id} is missing or unreadable",
            value={"change_id": record.id},
        )
    if sha256_hex(after) != record.sha_after:
        raise ChangeError(
            str(ErrorCode.TOOL_FAILED),
            f"proposed content for change {record.id} does not match its recorded sha256",
            value={"change_id": record.id},
        )
    target = workspace.resolve(record.path)
    rel = workspace.display(target)
    current_raw = await asyncio.to_thread(target.read_bytes) if target.is_file() else None
    current_sha = sha256_hex(current_raw) if current_raw is not None else None
    if current_sha != record.sha_before:
        raise ChangeError(
            str(ErrorCode.FS_STALE_VERSION),
            f"{rel} changed after change {record.id} was proposed; propose the patch again",
            value={"change_id": record.id, "path": rel},
        )
    await _atomic_write_target(
        target,
        after,
        change_id=record.id,
        rel=rel,
        expected_sha256=current_sha,
        expect_absent=current_sha is None,
    )
    journal.set_status(record.id, APPLIED)
    before = journal.backup_bytes(record)
    before_text = before.decode("utf-8", errors="replace") if before is not None else None
    diff, diff_truncated = unified_diff_text(
        before_text, after.decode("utf-8", errors="replace"), path=rel
    )
    return {
        "change_id": record.id,
        "path": rel,
        "applied": True,
        "status": APPLIED,
        "sha_after": record.sha_after,
        "diff": diff,
        "diff_truncated": diff_truncated,
    }


async def revert_record(
    workspace: Workspace,
    journal: ChangeJournal,
    record: ChangeRecord,
    *,
    session_id: str,
    force: bool = False,
    observation: ObservationSink | None = None,
) -> dict[str, JsonValue]:
    """撤销/丢弃单条变更。

    - `pending`：只标记 `discarded`，不改盘（提议本就未落盘）。
    - `applied`：把写前备份写回（新建的文件删除），校验当前内容仍等于 `sha_after`，
      不一致时默认拒绝（`FS_STALE_VERSION`），`force=True` 才覆盖；成功后原记录置 `reverted`。
      回滚本身会登记一条 `tool="revert_change"` 的新记录，使这次回滚也可被再次撤回。
    - `reverted` / `discarded`：明确拒绝（不能重复回滚）。
    """
    if record.session_id != session_id:
        raise _not_in_session(record)
    _assert_ownership(workspace, record)
    if record.status == PENDING:
        target = workspace.resolve(record.path)
        rel = workspace.display(target)
        journal.set_status(record.id, DISCARDED)
        return {
            "change_id": record.id,
            "path": rel,
            "reverted": False,
            "removed": False,
            "discarded": True,
            "status": DISCARDED,
            "action": "discarded",
        }
    if record.status in (REVERTED, DISCARDED):
        raise ChangeError(
            str(ErrorCode.TOOL_FAILED),
            f"change {record.id} has already been {record.status}; refusing to revert it again",
            value={"change_id": record.id, "status": record.status},
        )
    if record.status not in (PENDING, APPLIED):
        raise ChangeError(
            str(ErrorCode.TOOL_FAILED),
            f"change {record.id} is {record.status}; refusing to revert it",
            value={"change_id": record.id, "status": record.status},
        )
    # 原本存在的文件必须有写前备份才能恢复；新建文件的回滚是删除，不需要备份。
    if record.existed and not record.backup:
        raise ChangeError(
            str(ErrorCode.TOOL_FAILED),
            (
                f"change {record.id} has no backup (file exceeded the snapshot limit); "
                "cannot revert it automatically"
            ),
            value={"change_id": record.id},
        )
    before = journal.backup_bytes(record) if record.existed else b""
    if record.existed and before is None:
        raise ChangeError(
            str(ErrorCode.TOOL_FAILED),
            f"backup for change {record.id} is missing or unreadable",
            value={"change_id": record.id},
        )
    target = workspace.resolve(record.path)
    rel = workspace.display(target)
    current_raw = await asyncio.to_thread(target.read_bytes) if target.is_file() else None
    current_sha = sha256_hex(current_raw) if current_raw is not None else None
    if current_sha != record.sha_after and not force:
        raise ChangeError(
            str(ErrorCode.FS_STALE_VERSION),
            (
                f"{rel} was modified after change {record.id}; "
                "set force=true to overwrite those changes"
            ),
            value={"change_id": record.id, "path": rel},
        )
    if not record.existed:
        # 该变更是"新建文件"：回滚 = 删除它（并登记一条删除记录，使回滚本身也可撤回）。
        if target.is_file():
            if not force:
                # 删除前复核文件仍等于刚才校验的版本，缩小并发修改窗口（R2）；
                # unlink 本身同步执行，与后续台账登记之间没有 await（取消安全）。
                latest_raw = await asyncio.to_thread(target.read_bytes)
                if sha256_hex(latest_raw) != current_sha:
                    raise ChangeError(
                        str(ErrorCode.FS_STALE_VERSION),
                        (
                            f"{rel} was modified after change {record.id}; "
                            "set force=true to overwrite those changes"
                        ),
                        value={"change_id": record.id, "path": rel},
                    )
            try:
                target.unlink()
            except OSError as exc:
                raise ChangeError(
                    str(ErrorCode.TOOL_FAILED),
                    f"failed to remove {rel} for change {record.id}: {exc}",
                    value={"change_id": record.id, "path": rel},
                ) from exc
            # 删除成功后才登记回滚记录：删除失败不得留下虚假撤销记录。
            if current_raw is not None:
                journal.record(
                    path=rel,
                    existed=True,
                    before=current_raw,
                    sha_before=current_sha,
                    sha_after=None,
                    tool="revert_change",
                    session_id=session_id,
                    after_size=0,
                )
            removed = True
        else:
            removed = False
        if observation is not None:
            observation.forget(session_id, rel, workspace_root=str(workspace.root))
        journal.set_status(record.id, REVERTED)
        return {
            "change_id": record.id,
            "path": rel,
            "reverted": True,
            "removed": removed,
            "status": REVERTED,
            "action": "removed" if removed else "already_absent",
        }
    # 原本存在的文件：把写前备份原子写回；成功后才登记回滚记录并更新状态，
    # 写失败时目标文件保持当前内容且不产生虚假撤销记录。
    assert before is not None
    await _atomic_write_target(
        target,
        before,
        change_id=record.id,
        rel=rel,
        expected_sha256=current_sha,
        expect_absent=current_sha is None,
    )
    journal.record(
        path=rel,
        existed=current_raw is not None,
        before=current_raw,
        sha_before=current_sha,
        sha_after=record.sha_before,
        tool="revert_change",
        session_id=session_id,
        after_size=len(before),
    )
    restored_sha = sha256_hex(before)
    if observation is not None:
        observation.record(session_id, rel, restored_sha, workspace_root=str(workspace.root))
    journal.set_status(record.id, REVERTED)
    return {
        "change_id": record.id,
        "path": rel,
        "reverted": True,
        "removed": False,
        "status": REVERTED,
        "action": "restored",
    }


async def revert_session_changes(
    workspace: Workspace,
    journal: ChangeJournal,
    session_id: str,
    *,
    force: bool = False,
    observation: ObservationSink | None = None,
) -> dict[str, JsonValue]:
    """按创建时间**降序**逐条撤销该会话所有已应用的变更（后改先撤）。

    跳过 `tool="revert_change"` 的记录（它们本身就是回滚动作）。遇第一条失败即停，
    返回 `{"reverted": [...], "failed": {change_id, code, message} | None, "remaining": int}`，
    `remaining` 是停下时尚未撤销的已应用变更数（含失败那一条）。
    """
    records = [
        record
        for record in journal.list_records(session_id=session_id)
        if record.status == APPLIED and record.tool != "revert_change"
    ]
    records.sort(key=lambda item: (item.created_at, item.id), reverse=True)
    reverted: list[JsonValue] = []
    failed: dict[str, JsonValue] | None = None
    remaining = 0
    for index, record in enumerate(records):
        try:
            result = await revert_record(
                workspace,
                journal,
                record,
                session_id=session_id,
                force=force,
                observation=observation,
            )
        except ChangeError as exc:
            failed = {
                "change_id": record.id,
                "code": exc.code,
                "message": exc.message,
            }
            remaining = len(records) - index
            break
        except ExecError as exc:
            # 台账里的相对路径被篡改等越界错误：同样算这一条失败并停下，不继续操作。
            failed = {
                "change_id": record.id,
                "code": str(exc.code),
                "message": str(exc),
            }
            remaining = len(records) - index
            break
        reverted.append(result)
    return {"reverted": reverted, "failed": failed, "remaining": remaining}


def reconcile_intents(journal: ChangeJournal) -> dict[str, int]:
    """启动时核实未确认的 intent 记录：按目标文件真实字节判定替换是否成功。

    替换成功（内容等于 sha_after）→ 标记 applied，恢复可撤销；未落盘（仍等于
    sha_before 或仍不存在）→ 标记 failed；任何对不上的情况保留 intent（撤销拒绝）
    并记警告，绝不擅自覆盖或删除用户文件。
    """
    logger = logging.getLogger(__name__)
    stats = {"applied": 0, "failed": 0, "unresolved": 0}
    for record in journal.list_records(include_internal=True):
        if record.status != INTENT:
            continue
        if record.workspace_root is None:
            stats["unresolved"] += 1
            logger.warning("变更 %s 缺少工作区归属，保留未确认状态", record.id)
            continue
        try:
            target = Workspace(record.workspace_root).resolve(record.path)
            current = target.read_bytes() if target.is_file() else None
            current_sha = sha256_hex(current) if current is not None else None
        except (ExecError, OSError) as exc:
            stats["unresolved"] += 1
            logger.warning("变更 %s 目标不可核实：%s", record.id, exc)
            continue
        if current_sha == record.sha_after:
            journal.set_status(record.id, APPLIED)
            stats["applied"] += 1
        elif current_sha == record.sha_before or (not record.existed and current_sha is None):
            journal.set_status(record.id, FAILED)
            stats["failed"] += 1
        else:
            stats["unresolved"] += 1
            logger.warning("变更 %s 目标内容与前后指纹均不符，保留未确认状态", record.id)
    return stats


__all__ = [
    "APPLIED",
    "CHANGE_STATUSES",
    "DIFF_CONTEXT",
    "DIFF_MAX_CHARS",
    "DISCARDED",
    "FAILED",
    "INTENT",
    "MAX_BACKUP_BYTES",
    "PENDING",
    "REVERTED",
    "WORKSPACE_OWNERSHIP_MISMATCH",
    "WORKSPACE_OWNERSHIP_UNKNOWN",
    "ChangeError",
    "ChangeJournal",
    "ChangeRecord",
    "ObservationSink",
    "apply_pending",
    "plan_text_replacement",
    "reconcile_intents",
    "revert_record",
    "revert_session_changes",
    "sha256_hex",
    "unified_diff_text",
]
