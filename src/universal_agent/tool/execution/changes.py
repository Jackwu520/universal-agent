"""变更台账与统一 diff。

每次 `write_file` / `edit_file` / `revert_change` 落盘前，把被覆盖的原始字节备份到
**工作区之外**的台账目录（产品层传 `data_dir/changes`，测试可自选临时目录），并写一份
`meta.json` 记录 `change_id`、相对路径、是否原本存在、前后指纹与工具名。回滚时按
`change_id` 找回原字节写回，或删除当初新建的文件。

为什么放在工作区外：放进工作区会被 `grep`/`glob` 扫到，也会被 `delete_path` 或模型自己
删掉——备份必须活在工作区监狱碰不到的地方。越界约束与 `DeleteExecutor.snapshot` 相同：
根目录既不能在工作区内，也不能是工作区的祖先。

`unified_diff_text` 与台账放在同一模块：两者都是"写前/写后"的事实，前端变更卡读的
`diff` 字段就来自这里，口径只维护一份。
"""

from __future__ import annotations

import difflib
import json
import re
import tempfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from universal_agent.tool.execution.local import ExecError, Workspace

# 上下文行数：与常见 diff 工具一致，3 行足够看清改动落在哪段代码里。
DIFF_CONTEXT = 3
# diff 字段上限：工具结果会落盘到 tool/result 事件，不能让一次重排把日志撑爆。
DIFF_MAX_CHARS = 20_000
# 单文件备份上限：超大文件不做快照（如实标记 backup=false，回滚时拒绝而不是悄悄跳过）。
MAX_BACKUP_BYTES = 20 * 1024 * 1024
_CHANGE_ID = re.compile(r"^chg_[0-9a-f]{12}$")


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
        """登记一次变更：备份旧内容（若可备份）并写 meta。失败向上抛，由调用方决定是否继续。"""
        root = self._ensure_root()
        change_id = f"chg_{uuid4().hex[:12]}"
        folder = root / change_id
        folder.mkdir(parents=True, exist_ok=False)
        backup = existed and before is not None and len(before) <= MAX_BACKUP_BYTES
        if backup and before is not None:
            (folder / "before.bin").write_bytes(before)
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
        )
        (folder / "meta.json").write_text(
            json.dumps(record.to_json(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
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
        if not record.backup or self._root is None:
            return None
        try:
            return (self._root / record.id / "before.bin").read_bytes()
        except OSError:
            return None


__all__ = [
    "DIFF_CONTEXT",
    "DIFF_MAX_CHARS",
    "MAX_BACKUP_BYTES",
    "ChangeJournal",
    "ChangeRecord",
    "unified_diff_text",
]
