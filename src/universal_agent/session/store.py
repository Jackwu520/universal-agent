"""持久化：JSONL 是唯一事实，SQLite 索引推迟到真正多会话时再加（D/P-003）。

磁盘布局：

```
runs/<session_id>/
    meta.json        # 标题 / created / cwd / parent / format_version
    session.jsonl    # 事件流，append-only，每行一个事件
```

崩溃语义（这是本模块存在的全部理由）：

- **torn tail**：最后一行 JSON 不完整 → 丢弃并物理截断。这是进程在 write 途中被 kill 的正常形态。
- **中间行损坏** → 拒绝加载（`SESSION_CORRUPT`）。不去猜"可能坏在哪"，猜错就会静默吞对话。
- **未知事件类型** → 拒绝加载（fail-closed）。旧代码读新日志必须显式失败，而不是装作没看见。
- 写盘在 `asyncio.to_thread` 里做：文件 IO 会阻塞事件循环，`D-002` 的异步模型不能在这里破例。
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

from pydantic import Field, ValidationError

from universal_agent.kernel.errors import (
    ErrorCode,
    SessionError,
)
from universal_agent.kernel.fs import atomic_write_bytes as _atomic_write
from universal_agent.kernel.ids import ExternalModelName, SessionId
from universal_agent.model.types import StrictModel
from universal_agent.session.events import (
    SessionEvent,
    event_to_json,
)

FORMAT_VERSION = 1
META_FILE = "meta.json"
LOG_FILE = "session.jsonl"
# 删除的会话移到这里而不是物理删除。`list_meta` 只遍历一层且要求 meta.json，
# 所以 `_trash/<session>_<ts>/` 天然不会被当成会话列出来。
TRASH_DIR = "_trash"

# 同一日志文件的进程内排他锁（跨 store 实例 / to_thread 工作线程共享）。
# 文件 IO 都在 `asyncio.to_thread` 的线程里做；按解析后的日志路径取同一把锁，
# 避免并发 flush、取消后仍在执行的写线程、torn-tail 截断互相踩踏。
_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}


def _log_path_lock(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


class _PendingAppend:
    """一次“是否/写到哪”不确定的追加尝试（写入或同步报错，但尾部可能已有本次字节）。

    `payload` 是本次缓冲区原始事件字节（不含为分隔补的前导换行），`write_payload`
    是实际期望出现在 `start` 起的字节（可能含一个前导 `\n`）。
    `confirmed_payload_len` 表示 `payload` 前缀中已确认完整落盘的字节数：
    重试时旧事件已确认落盘但新增事件仍可能失败，此时只记录新增部分，绝不重复追加
    或回滚已确认的旧事件。
    """

    __slots__ = ("confirmed_payload_len", "error", "payload", "start", "write_payload")

    def __init__(
        self,
        start: int,
        payload: bytes,
        write_payload: bytes,
        error: BaseException,
        *,
        confirmed_payload_len: int = 0,
    ) -> None:
        self.start = start
        self.payload = payload
        self.write_payload = write_payload
        self.error = error
        self.confirmed_payload_len = confirmed_payload_len

    @property
    def error_text(self) -> str:
        return f"{type(self.error).__name__}: {self.error}"


# 按解析后的日志路径登记（与 _PATH_LOCKS 同样的进程内共享范围），读写都在路径锁内。
_PENDING_APPENDS: dict[str, _PendingAppend] = {}
# torn tail 安全截断失败时的读取快照与最后完整事件结尾：修复前拒绝对该日志追加。
_UNRESOLVED_TAILS: dict[str, tuple[bytes, int]] = {}


class Participant(StrictModel):
    """群聊会话的一位参与者（Agent Hub M2/M3）。

    `agent_id` 是稳定标识：`builtin:amo` 表示内置阿墨，`cli:<card-id>` 表示某个外部
    智能体（如 `cli:claude-code`）。`output_session` 指向保存该参与者原始输出的子会话
    （群聊可见消息落在群聊日志，完整过程留在子会话供审计）。`mode` 由写令牌控制：
    默认 `readonly`，只有领取了写任务（分配独立 worktree）的参与者才是 `write`。
    """

    agent_id: str
    name: str | None = None
    role: Literal["host", "member"] = "member"
    model: ExternalModelName | None = None
    mode: Literal["readonly", "write"] = "readonly"
    worktree: str | None = None
    ext_ref: str | None = None
    output_session: str | None = None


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
    # 外部智能体单聊绑定（Agent Hub M1）：agent_id 为 agenthub 卡片 id（如 `claude-code`），
    # None = 使用内置阿墨运行时。绑定后该会话的轮次由对应外部 CLI 适配器执行。
    agent_id: str | None = None
    # 外部 CLI 自己的会话/线程 id（续聊用）；由适配器从 CLI 输出中提取并回写。
    agent_thread: str | None = None
    # 群聊会话（Agent Hub M2）：普通单聊/单聊外部智能体为 `chat`；`group` 带参与者与路由策略。
    kind: Literal["chat", "group"] = "chat"
    participants: list[Participant] = Field(default_factory=list)
    # 群聊默认路由：`mention`（@点名，默认）/ `host`（阿墨主持）/ `parallel`（并行任务）。
    routing: Literal["mention", "host", "parallel"] = "mention"
    # 群聊轮次预算：本会话累计可发起的参与者调用次数上限；用尽后拒绝新调用。
    turn_budget: int = 24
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
        # 每会话一把异步锁：串行化 flush（含取消后仍在收尾的后台写线程）。
        self._flush_locks: dict[SessionId, asyncio.Lock] = {}

    def _flush_lock(self, session_id: SessionId) -> asyncio.Lock:
        lock = self._flush_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._flush_locks[session_id] = lock
        return lock

    # —— 路径 ——

    def session_dir(self, session_id: SessionId) -> Path:
        return self.root / session_id

    def log_path(self, session_id: SessionId) -> Path:
        return self.session_dir(session_id) / LOG_FILE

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
        """把缓冲追加落盘；只有写入成功后才移除本次已写的缓冲前缀。

        - 每会话串行化：并发 flush 不会各自并发写同一个文件导致行交错/倒序。
        - 写失败保留缓冲供重试（磁盘尾部回滚在 `_write_sync` 内完成）。
        - 调用方异步取消时后台写线程可能仍在执行：锁与缓冲清理延后到线程结束，
          下一个 flush 会等待它完成，不会并发写或重复写同一批事件。
        """
        lock = self._flush_lock(session_id)
        await lock.acquire()
        released = False
        try:
            buffer = self._buffers.get(session_id)
            if not buffer:
                released = True
                lock.release()
                return
            flushed = list(buffer)
            payload = ("\n".join(flushed) + "\n").encode("utf-8")
            write_task: asyncio.Task[None] = asyncio.ensure_future(
                asyncio.to_thread(self._write_sync, session_id, payload, durable)
            )
            try:
                await asyncio.shield(write_task)
            except asyncio.CancelledError:
                # 调用方取消：写线程仍在跑。把"成功则移除已写前缀 / 释放锁"延后到线程结束。
                def _finish_cancelled(task: asyncio.Future[None]) -> None:
                    try:
                        self._finish_flush(session_id, flushed, task, suppress=True)
                    finally:
                        lock.release()

                write_task.add_done_callback(_finish_cancelled)
                released = True
                raise
            except BaseException:
                if not write_task.done():

                    def _finish_abandoned(task: asyncio.Future[None]) -> None:
                        try:
                            task.exception()
                        finally:
                            lock.release()

                    write_task.add_done_callback(_finish_abandoned)
                    released = True
                else:
                    # 写线程已失败（如 OSError）：缓冲保持原样，释放锁后由调用方重试。
                    try:
                        write_task.exception()
                    finally:
                        released = True
                        lock.release()
                raise
            self._finish_flush(session_id, flushed, write_task, suppress=False)
            released = True
            lock.release()
        finally:
            if not released:
                lock.release()

    def _finish_flush(
        self,
        session_id: SessionId,
        flushed: list[str],
        task: asyncio.Future[None],
        *,
        suppress: bool,
    ) -> None:
        try:
            task.result()
        except BaseException:
            # 失败时不删除缓冲：调用方重试会重新写入同一批事件（尾部已由 _write_sync 回滚）。
            if suppress:
                return
            raise
        self._remove_flushed_prefix(session_id, flushed)

    def _remove_flushed_prefix(self, session_id: SessionId, flushed: list[str]) -> None:
        """只移除本次成功写入的前缀；写入期间新 append 的事件保留在缓冲中。"""
        buffer = self._buffers.get(session_id)
        if not buffer:
            return
        count = len(flushed)
        if len(buffer) >= count and buffer[:count] == flushed:
            del buffer[:count]

    def _write_sync(self, session_id: SessionId, payload: bytes, durable: bool) -> None:
        path = self.log_path(session_id)
        with _log_path_lock(path):
            key = str(path.resolve())
            unresolved = _UNRESOLVED_TAILS.get(key)
            if unresolved is not None:
                snapshot_raw, good_end = unresolved
                if not self._truncate_torn_tail(path, snapshot_raw, good_end):
                    raise SessionError(
                        "session log has an unresolved torn tail; refusing to append",
                        code=ErrorCode.SESSION_CORRUPT,
                        details={"session_id": str(session_id)},
                    )
                _UNRESOLVED_TAILS.pop(key, None)
            pending = _PENDING_APPENDS.get(key)
            confirmed_raw = 0
            if pending is not None:
                # R5：未决的旧 payload 必须仍是本次缓冲 payload 的前缀，否则无法判断
                # 哪些事件已落盘/哪些是新增，明确失败而不是猜测追加。
                if not payload.startswith(pending.payload):
                    raise SessionError(
                        "session log pending append no longer matches buffered events; "
                        f"refusing to append; original_error={pending.error_text}",
                        code=ErrorCode.SESSION_CORRUPT,
                        details={
                            "session_id": str(session_id),
                            "original_error": pending.error_text,
                        },
                        cause=pending.error,
                    )
                mode = self._resolve_pending_append(path, pending)
                if mode == "reset":
                    # 起点处没有本次残留（已精确回滚/本就未写入）：重写全部缓冲事件。
                    _PENDING_APPENDS.pop(key, None)
                    confirmed_raw = 0
                elif mode == "prefix":
                    # 仅已确认前缀仍在盘上，其后的不确定尾字节已回滚：只记录已确认前缀，
                    # 直到本次完整成功前保留，避免下次重试重复写已确认事件。
                    confirmed_raw = pending.confirmed_payload_len
                    sep_len = len(pending.write_payload) - len(pending.payload)
                    _PENDING_APPENDS[key] = _PendingAppend(
                        pending.start,
                        pending.payload[:confirmed_raw],
                        pending.write_payload[: sep_len + confirmed_raw],
                        pending.error,
                        confirmed_payload_len=confirmed_raw,
                    )
                else:
                    # old payload 已完整在盘：绝不重复追加，仅追加其后的新增事件。
                    confirmed_raw = len(pending.payload)
                    if mode == "complete_extra" and len(payload) > confirmed_raw:
                        raise SessionError(
                            "session log tail has foreign bytes after uncertain append; "
                            f"refusing to append; original_error={pending.error_text}",
                            code=ErrorCode.SESSION_CORRUPT,
                            details={
                                "session_id": str(session_id),
                                "original_error": pending.error_text,
                            },
                            cause=pending.error,
                        )
            remaining = payload[confirmed_raw:]
            if not remaining:
                if pending is not None:
                    if durable:
                        self._fsync_confirmed_append(path, pending)
                    _PENDING_APPENDS.pop(key, None)
                return
            start = path.stat().st_size if path.exists() else 0
            write_payload = remaining
            if start > 0 and not self._ends_with_newline(path, start):
                # 最后一条完整记录缺尾部换行（崩溃或外部编辑）：先补换行分隔，
                # 否则新事件会与上一行 JSON 粘连，重读时整条记录解析失败。
                write_payload = b"\n" + remaining
            try:
                with path.open("ab") as handle:
                    handle.write(write_payload)
                    handle.flush()
                    if durable:
                        os.fsync(handle.fileno())
            except BaseException as exc:
                status, rollback_error = self._rollback_partial_append(path, start, write_payload)
                if status in ("none", "truncated"):
                    # 本次追加未落盘（或已精确回滚）：保留缓冲与已确认前缀标记，原样抛出供重试。
                    raise
                # 结果不确定（完整已落盘但同步失败 / 回滚失败 / 出现他方字节）：
                # 登记待核对状态并显式失败，保留完整原始异常信息。
                old_marker = pending if (pending is not None and confirmed_raw > 0) else None
                if old_marker is not None and write_payload == remaining:
                    sep_len = len(old_marker.write_payload) - len(old_marker.payload)
                    base_wp = old_marker.write_payload[: sep_len + confirmed_raw]
                    _PENDING_APPENDS[key] = _PendingAppend(
                        old_marker.start,
                        payload,
                        base_wp + write_payload,
                        exc,
                        confirmed_payload_len=confirmed_raw,
                    )
                elif confirmed_raw > 0:
                    # 已确认前缀之后的写入附带意外分隔字节：只登记新增段，下次显式失败不死循环。
                    _PENDING_APPENDS[key] = _PendingAppend(start, remaining, write_payload, exc)
                else:
                    _PENDING_APPENDS[key] = _PendingAppend(start, payload, write_payload, exc)
                original_error = f"{type(exc).__name__}: {exc}"
                raise SessionError(
                    f"session log append status uncertain: {original_error}; rollback={status}"
                    + (f" ({rollback_error})" if rollback_error else ""),
                    code=ErrorCode.SESSION_CORRUPT,
                    details={
                        "session_id": str(session_id),
                        "original_error": original_error,
                        "rollback": status,
                        "rollback_error": rollback_error,
                    },
                    cause=exc,
                ) from exc
            _PENDING_APPENDS.pop(key, None)
            return

    def _fsync_confirmed_append(self, path: Path, pending: _PendingAppend) -> None:
        """pending 覆盖的字节已确认在盘，durable 追加补 fsync；失败显式报错并保留未决记录。"""
        try:
            with path.open("r+b") as handle:
                os.fsync(handle.fileno())
        except OSError as exc:
            raise SessionError(
                "previous append is on disk but fsync is still failing: "
                f"{type(exc).__name__}: {exc}; original_error={pending.error_text}",
                code=ErrorCode.SESSION_CORRUPT,
                details={"original_error": pending.error_text},
                cause=pending.error,
            ) from exc

    def _resolve_pending_append(self, path: Path, pending: _PendingAppend) -> str:
        """核对上次“结果不确定”的写入在磁盘上的实际状态。

        返回：
        - "reset"：起点处没有本次残留（或已精确回滚），可从当前文件尾重写全部缓冲事件；
        - "prefix"：仅已确认前缀（`confirmed_payload_len`）在盘，其后不确定尾已精确回滚；
        - "complete"：pending.payload 已完整在盘，其后无额外字节；
        - "complete_extra"：pending.payload 已完整在盘，其后另有他方字节（不删除他方数据）。
        无法安全判断时显式失败，绝不重复追加，也不截断他方数据。
        """
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise SessionError(
                "cannot verify previous uncertain append: stat failed: "
                f"{type(exc).__name__}: {exc}; original_error={pending.error_text}",
                code=ErrorCode.SESSION_CORRUPT,
                details={"original_error": pending.error_text},
                cause=exc,
            ) from exc
        if size < pending.start:
            return "reset"
        try:
            with path.open("rb") as handle:
                handle.seek(pending.start)
                tail = handle.read()
        except OSError as exc:
            raise SessionError(
                "cannot verify previous uncertain append: read failed: "
                f"{type(exc).__name__}: {exc}; original_error={pending.error_text}",
                code=ErrorCode.SESSION_CORRUPT,
                details={"original_error": pending.error_text},
                cause=exc,
            ) from exc
        wp = pending.write_payload
        sep_len = len(wp) - len(pending.payload)
        confirmed_w = sep_len + pending.confirmed_payload_len
        if confirmed_w > 0:
            if len(tail) < confirmed_w or tail[:confirmed_w] != wp[:confirmed_w]:
                raise SessionError(
                    "session log previously confirmed append no longer matches disk; "
                    f"refusing to append; original_error={pending.error_text}",
                    code=ErrorCode.SESSION_CORRUPT,
                    details={"original_error": pending.error_text},
                    cause=pending.error,
                )
            expected_rest = wp[confirmed_w:]
            actual_rest = tail[confirmed_w:]
            if actual_rest.startswith(expected_rest):
                return "complete_extra" if len(actual_rest) > len(expected_rest) else "complete"
            if expected_rest.startswith(actual_rest):
                # 仅已确认前缀之后的新增字节不确定：只回滚这一段，保留全部已确认旧事件。
                if actual_rest:
                    status, rollback_error = self._rollback_partial_append(
                        path, pending.start + confirmed_w, expected_rest
                    )
                    if status not in ("none", "truncated"):
                        raise SessionError(
                            "cannot roll back uncertain append suffix: "
                            f"status={status}"
                            + (f" ({rollback_error})" if rollback_error else "")
                            + f"; original_error={pending.error_text}",
                            code=ErrorCode.SESSION_CORRUPT,
                            details={
                                "original_error": pending.error_text,
                                "rollback": status,
                                "rollback_error": rollback_error,
                            },
                            cause=pending.error,
                        )
                return "prefix"
            raise SessionError(
                "session log tail changed after uncertain append (foreign content); "
                f"refusing to append; original_error={pending.error_text}",
                code=ErrorCode.SESSION_CORRUPT,
                details={"original_error": pending.error_text},
                cause=pending.error,
            )
        if tail.startswith(wp):
            return "complete_extra" if len(tail) > len(wp) else "complete"
        if wp.startswith(tail):
            # 尾部只是本次期望字节的前缀：再尝试精确回滚。
            status, rollback_error = self._rollback_partial_append(path, pending.start, wp)
            if status in ("none", "truncated"):
                return "reset"
            raise SessionError(
                "cannot roll back previous uncertain append tail: "
                f"status={status}"
                + (f" ({rollback_error})" if rollback_error else "")
                + f"; original_error={pending.error_text}",
                code=ErrorCode.SESSION_CORRUPT,
                details={
                    "original_error": pending.error_text,
                    "rollback": status,
                    "rollback_error": rollback_error,
                },
                cause=pending.error,
            )
        raise SessionError(
            "session log tail changed after uncertain append (foreign content); "
            f"refusing to append; original_error={pending.error_text}",
            code=ErrorCode.SESSION_CORRUPT,
            details={"original_error": pending.error_text},
            cause=pending.error,
        )

    @staticmethod
    def _ends_with_newline(path: Path, size: int) -> bool:
        try:
            with path.open("rb") as handle:
                handle.seek(size - 1)
                return handle.read(1) == b"\n"
        except OSError:
            # 无法确认时按“缺换行”处理：多一个空行对解析无害，粘连会让历史不可读。
            return False

    @staticmethod
    def _rollback_partial_append(path: Path, start: int, payload: bytes) -> tuple[str, str]:
        """核对并回滚本次失败写入落到尾部的字节。

        返回 (status, error_text)：
        - "none"：文件不存在或尾部未增长，没有本次残留；
        - "truncated"：尾部恰为本次 payload 前缀且已截回 start；
        - "already_present"：尾部已包含完整 payload（可能其后还有他方字节），不截断；
        - "failed"：需要回滚但无法确认/截断失败，磁盘状态不确定；
        - "foreign"：尾部内容与本次 payload 不匹配（他方写入），不得截断。
        """
        try:
            size = path.stat().st_size
        except OSError:
            return "none", ""
        if size <= start:
            return "none", ""
        try:
            fd = os.open(path, os.O_RDWR)
        except OSError as exc:
            return "failed", f"{type(exc).__name__}: {exc}"
        try:
            end = os.lseek(fd, 0, os.SEEK_END)
            length = end - start
            if length <= 0:
                return "none", ""
            read_len = min(length, len(payload))
            os.lseek(fd, start, os.SEEK_SET)
            chunks: list[bytes] = []
            remaining = read_len
            while remaining > 0:
                chunk = os.read(fd, remaining)
                if not chunk:
                    return "failed", "short read while verifying tail"
                chunks.append(chunk)
                remaining -= len(chunk)
            if b"".join(chunks) != payload[:read_len]:
                return "foreign", ""
            if length >= len(payload):
                return "already_present", ""
            try:
                os.ftruncate(fd, start)
            except OSError as exc:
                return "failed", f"{type(exc).__name__}: {exc}"
            return "truncated", ""
        except OSError as exc:
            return "failed", f"{type(exc).__name__}: {exc}"
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    # —— 读 ——

    async def load(self, session_id: SessionId) -> list[SessionEvent]:
        return await asyncio.to_thread(self._load_sync, session_id)

    def _load_sync(self, session_id: SessionId) -> list[SessionEvent]:
        path = self.log_path(session_id)
        if not path.exists():
            raise SessionError(f"session not found: {session_id}", code=ErrorCode.SESSION_NOT_FOUND)

        with _log_path_lock(path):
            key = str(path.resolve())
            raw = path.read_bytes()
            events: list[SessionEvent] = []
            good_end = 0
            # 按字节 '\n' 切分（不能用 bytes.splitlines：损坏尾部里的裸 \r/控制字符
            # 会被当成换行切碎，使真正的中间损坏被误判成尾部）。
            slices: list[tuple[int, bytes]] = []
            cursor = 0
            while cursor < len(raw):
                newline = raw.find(b"\n", cursor)
                if newline == -1:
                    slices.append((cursor, raw[cursor:]))
                    break
                slices.append((cursor, raw[cursor : newline + 1]))
                cursor = newline + 1
            tail_unresolved = False

            for start, line in slices:
                offset = start + len(line)
                if not line.strip():
                    good_end = offset
                    continue
                try:
                    payload = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    if offset >= len(raw):
                        # torn tail：进程在写这一行时被杀（可能截在 UTF-8 多字节中间）。
                        # 仅在确认文件未被其他写入者改动时原地截断到最后完整事件；
                        # 截断失败时保留文件原样并登记未决尾部，阻止后续追加造成二次损坏。
                        if self._truncate_torn_tail(path, raw, good_end):
                            _UNRESOLVED_TAILS.pop(key, None)
                        else:
                            _UNRESOLVED_TAILS[key] = (raw, good_end)
                            tail_unresolved = True
                        break
                    raise SessionError(
                        f"corrupt session log at byte {start}",
                        code=ErrorCode.SESSION_CORRUPT,
                        details={"session_id": str(session_id), "byte_offset": start},
                    ) from None
                try:
                    event = SessionEvent.model_validate(payload)
                except ValidationError as exc:
                    # JSON 合法但事件不合法：这是版本/类型问题，不是断电，绝不截断。
                    raise SessionError(
                        f"invalid event at seq {len(events)}: {exc}",
                        code=ErrorCode.SESSION_CORRUPT,
                        details={"session_id": str(session_id), "byte_offset": start},
                    ) from exc
                if event.seq != len(events):
                    raise SessionError(
                        f"event sequence gap: expected {len(events)}, got {event.seq}",
                        code=ErrorCode.SESSION_SEQ_GAP,
                        details={
                            "session_id": str(session_id),
                            "expected": len(events),
                            "got": event.seq,
                        },
                    )
                events.append(event)
                good_end = offset

            if not tail_unresolved:
                _UNRESOLVED_TAILS.pop(key, None)
            return events

    @staticmethod
    def _truncate_torn_tail(path: Path, snapshot_raw: bytes, good_end: int) -> bool:
        """只在能确认文件未被其他写入者改动时截掉 torn tail（保留全部有效事件）。

        不整文件重写：打开同一文件 `r+b` 读取当前完整字节并逐字节比对解析快照；
        一致才 `seek(good_end)+truncate()`，只截掉尾部损坏字节，之前的完整事件
        原封不动。若文件已变化或无法打开写句柄，放弃截断而非用旧快照覆盖。
        """
        try:
            with path.open("r+b") as handle:
                current = handle.read()
                if current != snapshot_raw:
                    return False
                handle.seek(good_end)
                handle.truncate()
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
                return True
        except OSError:
            return False

    async def read_meta(self, session_id: SessionId) -> SessionMeta:
        return await asyncio.to_thread(self._read_meta_sync, session_id)

    def _read_meta_sync(self, session_id: SessionId) -> SessionMeta:
        return self._read_meta_at(self.session_dir(session_id) / META_FILE, session_id)

    @staticmethod
    def _read_meta_at(path: Path, session_id: SessionId) -> SessionMeta:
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

    async def deletion_outcome(self, session_id: SessionId) -> bool | None:
        """删除意图对账：已移入回收站 / 原记录在位 / 未知。不修改文件。"""
        return await asyncio.to_thread(self._deletion_outcome_sync, session_id)

    def _deletion_outcome_sync(self, session_id: SessionId) -> bool | None:
        directory = self.session_dir(session_id)
        try:
            try:
                directory.lstat()
            except FileNotFoundError:
                # 仅缺 meta、整个存储掉线、或没有此会话的回收记录都不能确认删除。
                trash = self.root / TRASH_DIR
                if trash.resolve(strict=True) != trash.absolute():
                    return None
                for entry in trash.iterdir():
                    if not entry.name.startswith(f"{session_id}_"):
                        continue
                    path = entry / META_FILE
                    if path.resolve(strict=True) != path.absolute():
                        return None
                    meta = self._read_meta_at(path, session_id)
                    if meta.session_id == session_id:
                        return True
                return None
            path = directory / META_FILE
            if path.resolve(strict=True) != path.absolute():
                return None
            return False if self._read_meta_sync(session_id).session_id == session_id else None
        except (OSError, RuntimeError, SessionError, ValueError):
            return None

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
        with _log_path_lock(self.log_path(session_id)):
            # 先丢缓冲：否则后续 flush 会把已删除会话的事件文件重新创建出来。
            self._buffers.pop(session_id, None)
            key = str(self.log_path(session_id).resolve())
            _PENDING_APPENDS.pop(key, None)
            _UNRESOLVED_TAILS.pop(key, None)
            trash = self.root / TRASH_DIR
            trash.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
            directory.rename(trash / f"{session_id}_{stamp}")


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
    "JsonlStore",
    "Participant",
    "SessionMeta",
    "SessionStore",
    "new_meta",
]
