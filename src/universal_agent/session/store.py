"""持久化：JSONL 是唯一事实，SQLite 索引推迟到真正多会话时再加（D/P-003）。

磁盘布局：

```
runs/<session_id>/
    meta.json        # 标题 / created / cwd / parent / format_version
    session.jsonl    # 事件流，append-only，每行一个事件
    blobs/<sha256>   # 超大工具结果 / 图片（D-011）
```

崩溃语义（这是本模块存在的全部理由）：

- **torn tail**：最后一行 JSON 不完整 → 丢弃并物理截断。这是进程在 write 途中被 kill 的正常形态。
- **中间行损坏** → 拒绝加载（`SESSION_CORRUPT`）。不去猜"可能坏在哪"，猜错就会静默吞对话。
- **未知事件类型** → 拒绝加载（fail-closed）。旧代码读新日志必须显式失败，而不是装作没看见。
- 写盘在 `asyncio.to_thread` 里做：文件 IO 会阻塞事件循环，`D-002` 的异步模型不能在这里破例。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError

from universal_agent.kernel.errors import (
    ErrorCode,
    SessionError,
)
from universal_agent.kernel.ids import SessionId
from universal_agent.model.types import StrictModel
from universal_agent.session.events import (
    SessionEvent,
    event_to_json,
)

FORMAT_VERSION = 1
META_FILE = "meta.json"
LOG_FILE = "session.jsonl"
BLOB_DIR = "blobs"
# 删除的会话移到这里而不是物理删除。`list_meta` 只遍历一层且要求 meta.json，
# 所以 `_trash/<session>_<ts>/` 天然不会被当成会话列出来。
TRASH_DIR = "_trash"


class SessionMeta(StrictModel):
    session_id: str
    title: str | None = None
    created: datetime
    cwd: str | None = None
    parent_session: str | None = None
    # 子代理会话的只读标记（结构化字段，不编码进 title——标题可被用户/模型改动）。
    readonly: bool = False
    # 个人会话：不加载项目 AGENTS.md。默认 False 保持 CLI/桌面/项目工作兼容；
    # 从聊天 UI 新建的会话由前端显式置 True，避免默认 cwd 落在服务安装仓库时
    # 无端继承那份项目规范。判据在会话上，切换工作区进入项目后新建的会话仍可置 False。
    personal: bool = False
    # 会话级模型选择（`models.json` 档案 id）。None = 跟随默认模型；子代理会话继承父会话。
    model_id: str | None = None
    format_version: int = FORMAT_VERSION


class SessionStore(Protocol):
    """存储端口。`append` 只入内存缓冲，落盘由 `flush` 决定——批量写 + 检查点 fsync。"""

    def append(self, session_id: SessionId, event: SessionEvent) -> None: ...

    async def flush(self, session_id: SessionId, *, durable: bool = False) -> None: ...

    async def load(self, session_id: SessionId) -> list[SessionEvent]: ...

    async def create(self, meta: SessionMeta) -> None: ...

    async def read_meta(self, session_id: SessionId) -> SessionMeta: ...

    async def list_meta(self) -> list[SessionMeta]: ...

    async def update_meta(self, meta: SessionMeta) -> None: ...

    async def delete(self, session_id: SessionId) -> None: ...

    async def close(self) -> None: ...


class JsonlStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._buffers: dict[SessionId, list[str]] = {}

    # —— 路径 ——

    def session_dir(self, session_id: SessionId) -> Path:
        return self.root / session_id

    def log_path(self, session_id: SessionId) -> Path:
        return self.session_dir(session_id) / LOG_FILE

    def blob_store(self, session_id: SessionId) -> BlobStore:
        return BlobStore(self.session_dir(session_id) / BLOB_DIR)

    # —— 写 ——

    async def create(self, meta: SessionMeta) -> None:
        await asyncio.to_thread(self._create_sync, meta)

    def _create_sync(self, meta: SessionMeta) -> None:
        directory = self.session_dir(SessionId(meta.session_id))
        directory.mkdir(parents=True, exist_ok=True)
        meta_path = directory / META_FILE
        if meta_path.exists():
            raise SessionError(
                f"session already exists: {meta.session_id}", code=ErrorCode.SESSION_CORRUPT
            )
        _atomic_write(meta_path, meta.model_dump_json(indent=2).encode("utf-8"))
        # 事件文件必须在 create 时就存在：否则"空会话"与"会话不存在"无法区分。
        self.log_path(SessionId(meta.session_id)).touch()

    def append(self, session_id: SessionId, event: SessionEvent) -> None:
        """只入内存缓冲。事件信封里不带 session_id，归属由调用方给出。"""
        self._buffers.setdefault(session_id, []).append(event_to_json(event))

    async def flush(self, session_id: SessionId, *, durable: bool = False) -> None:
        lines = self._buffers.get(session_id)
        if not lines:
            return
        payload = ("\n".join(lines) + "\n").encode("utf-8")
        lines.clear()
        await asyncio.to_thread(self._write_sync, session_id, payload, durable)

    def _write_sync(self, session_id: SessionId, payload: bytes, durable: bool) -> None:
        path = self.log_path(session_id)
        with path.open("ab") as handle:
            handle.write(payload)
            handle.flush()
            if durable:
                os.fsync(handle.fileno())

    # —— 读 ——

    async def load(self, session_id: SessionId) -> list[SessionEvent]:
        return await asyncio.to_thread(self._load_sync, session_id)

    def _load_sync(self, session_id: SessionId) -> list[SessionEvent]:
        path = self.log_path(session_id)
        if not path.exists():
            raise SessionError(f"session not found: {session_id}", code=ErrorCode.SESSION_NOT_FOUND)

        raw = path.read_bytes()
        events: list[SessionEvent] = []
        offset = 0
        good_end = 0

        for line in raw.splitlines(keepends=True):
            start = offset
            offset += len(line)
            if not line.strip():
                good_end = offset
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                if offset >= len(raw):
                    # torn tail：进程在写这一行时被杀。截断到最后一个完整事件。
                    path.write_bytes(raw[:good_end])
                    break
                raise SessionError(
                    f"corrupt session log at byte {start}",
                    code=ErrorCode.SESSION_CORRUPT,
                    details={"session_id": session_id, "byte_offset": start},
                ) from None
            try:
                event = SessionEvent.model_validate(payload)
            except ValidationError as exc:
                # JSON 合法但事件不合法：这是版本/类型问题，不是断电，绝不截断。
                raise SessionError(
                    f"invalid event at seq {len(events)}: {exc}",
                    code=ErrorCode.SESSION_CORRUPT,
                    details={"session_id": session_id, "byte_offset": start},
                ) from exc
            if event.seq != len(events):
                raise SessionError(
                    f"event sequence gap: expected {len(events)}, got {event.seq}",
                    code=ErrorCode.SESSION_SEQ_GAP,
                    details={"session_id": session_id, "expected": len(events), "got": event.seq},
                )
            events.append(event)
            good_end = offset

        return events

    async def read_meta(self, session_id: SessionId) -> SessionMeta:
        return await asyncio.to_thread(self._read_meta_sync, session_id)

    def _read_meta_sync(self, session_id: SessionId) -> SessionMeta:
        path = self.session_dir(session_id) / META_FILE
        if not path.exists():
            raise SessionError(f"session not found: {session_id}", code=ErrorCode.SESSION_NOT_FOUND)
        try:
            return SessionMeta.model_validate_json(path.read_text(encoding="utf-8"))
        except ValidationError as exc:
            raise SessionError(
                f"invalid session meta: {session_id}", code=ErrorCode.SESSION_CORRUPT
            ) from exc

    async def list_meta(self) -> list[SessionMeta]:
        return await asyncio.to_thread(self._list_meta_sync)

    def _list_meta_sync(self) -> list[SessionMeta]:
        if not self.root.exists():
            return []
        metas: list[SessionMeta] = []
        for child in sorted(self.root.iterdir()):
            meta_path = child / META_FILE
            if not child.is_dir() or not meta_path.exists():
                continue
            try:
                metas.append(SessionMeta.model_validate_json(meta_path.read_text(encoding="utf-8")))
            except ValidationError:
                # 列表是派生视图，坏掉的会话不应该让整个列表打不开；详情在 load 时才报错。
                continue
        metas.sort(key=lambda meta: meta.created, reverse=True)
        return metas

    async def close(self) -> None:
        # 未 flush 的缓冲在这里丢弃是刻意的：能走到 close 说明调用方已经做过检查点 flush。
        self._buffers.clear()

    # —— 元数据变更与删除 ——

    async def update_meta(self, meta: SessionMeta) -> None:
        """改写 meta.json。只动标题一类的元信息，不碰事件流。"""
        await asyncio.to_thread(self._update_meta_sync, meta)

    def _update_meta_sync(self, meta: SessionMeta) -> None:
        meta_path = self.session_dir(SessionId(meta.session_id)) / META_FILE
        if not meta_path.exists():
            raise SessionError(
                f"session not found: {meta.session_id}", code=ErrorCode.SESSION_NOT_FOUND
            )
        _atomic_write(meta_path, meta.model_dump_json(indent=2).encode("utf-8"))

    async def delete(self, session_id: SessionId) -> None:
        """删除会话：移进 `_trash/`，不 `rmtree`。

        误删一次会话等于丢掉整段对话历史，而"确认框"只能降低概率不能消除。
        移到回收目录的成本是一个 rename，代价远低于不可逆。
        """
        await asyncio.to_thread(self._delete_sync, session_id)

    def _delete_sync(self, session_id: SessionId) -> None:
        directory = self.session_dir(session_id)
        if not directory.exists():
            raise SessionError(f"session not found: {session_id}", code=ErrorCode.SESSION_NOT_FOUND)
        # 先丢缓冲：否则后续 flush 会把已删除会话的事件文件重新创建出来。
        self._buffers.pop(session_id, None)
        trash = self.root / TRASH_DIR
        trash.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        directory.rename(trash / f"{session_id}_{stamp}")


class BlobStore:
    """内容寻址存储。同一份内容只落一次盘，事件里只存 sha256 引用。"""

    def __init__(self, root: Path) -> None:
        self.root = root

    def put(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        path = self.root / digest
        if not path.exists():
            self.root.mkdir(parents=True, exist_ok=True)
            _atomic_write(path, data)
        return digest

    def get(self, digest: str) -> bytes:
        path = self.root / digest
        if not path.exists():
            raise SessionError(f"blob not found: {digest}", code=ErrorCode.SESSION_CORRUPT)
        return path.read_bytes()

    def path_for(self, digest: str) -> Path:
        return self.root / digest


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def new_meta(
    session_id: SessionId,
    *,
    created: datetime,
    title: str | None = None,
    cwd: str | None = None,
) -> SessionMeta:
    """时间由调用方（注入的 Clock）给出，不用 `datetime.now()`：会话列表排序要可测。"""
    return SessionMeta(session_id=str(session_id), title=title, cwd=cwd, created=created)


__all__ = [
    "FORMAT_VERSION",
    "BlobStore",
    "JsonlStore",
    "SessionMeta",
    "SessionStore",
    "new_meta",
]
