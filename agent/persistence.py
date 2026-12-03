"""会话持久化：JSONL 追加日志 + 崩溃恢复。

对应 DeepSeek Harness：`packages/session/session-persistence-jsonl`
（我们只实现它 `compression: 'none'` 的那条路径：一行一个事件的纯文本日志）。

选型理由（已与用户确认）：**纯 JSONL 单文件**。
    - 记事本能直接打开，调试时不用先解压
    - 零依赖（Python 3.13 没有内置 zstd，引第三方库不值得）
    - 与 dsh 的 raw 路径同形，学到的机制可以直接对照

五条不能省的机制，每一条都对应一种"能写却读不回来"的故障：

1. **惰性物化**（lazy materialization）
   `create()` 不碰磁盘，第一次 `append()` 才写 header 并落盘。
   dsh 的原话：a created-but-never-appended session leaves nothing on disk。
   否则"建了会话却没说话"会留下一堆只有 header 的垃圾目录。

2. **写失败回滚长度**
   写入或 fsync 失败时把文件截断回写入前的位置。
   不回滚的后果很隐蔽：留下半行 → 下次加载按 torn tail 丢弃 →
   丢掉的正是"已经报告过成功"的那条事件。**报成功却丢了，比报失败更糟。**

3. **torn tail 丢弃而非报错**
   最后一行没有换行符 = 崩溃恰好发生在写一半的位置，这是**正常现象**。
   报错等于让崩溃过的会话永远打不开。但要注意：
   完整行里的 JSON 语法错误**不是** torn tail，那是真损坏，必须拒绝。

4. **seq 连续性校验**
   seq 是 replace 遮蔽区间的**地址**。断一号，`[start, end]` 就整体错位，
   压缩会遮掉不该遮的、留下该遮的——而且不报错，表现为"模型突然失忆"。

5. **单写者**
   两个进程同时追加会交错出坏行，且事后无法修复（无法判断哪半句属于谁）。
   用独立的 `session.lock` 文件做内核锁：Windows 走 `msvcrt.locking`，
   POSIX 走 `flock`。锁文件独立于日志文件，是为了能在日志还不存在时就先锁。
"""

from __future__ import annotations

import json
import os
import platform
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

from .codec import CodecError, UnsupportedEventError, dumps_event, loads_event
from .repair import RepairReport, apply_interrupted_closers
from .session import Session, SessionEvent

FORMAT_VERSION = 1
HEADER_KIND = "session/header"
LOG_FILENAME = "session.jsonl"
LOCK_FILENAME = "session.lock"

# 会话 id 会直接变成目录名，所以必须白名单式校验。
# 黑名单（禁止 ".." 之类）永远漏，白名单不会。
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class SessionFormatError(Exception):
    """日志格式问题：版本不支持、结构损坏、类型不认识。"""


class SessionCorruptionError(SessionFormatError):
    """完整行里出现结构性损坏（不是文件末尾被截断）。"""


class SessionUnsupportedError(SessionFormatError):
    """日志由更新（或更旧）的格式版本写入，本版本拒绝解释。"""


class SessionLockedError(Exception):
    """已有另一个写入者持有该会话。"""


class SessionNotFoundError(FileNotFoundError):
    """会话日志不存在。"""


class SessionExistsError(Exception):
    """会话 id 已被占用。"""


@dataclass(frozen=True)
class SessionHeader:
    """日志第一行。它不是事件，不占 seq。

    request_key 存这里的原因：路由亲和键是会话的属性。恢复会话时沿用同一个值，
    "同一段对话"才在 provider 那边还是同一段对话；每次重启换一个 key，
    等于主动把请求打散到不同副本，缓存从第一秒起就指望不上。
    """

    session_id: str
    format_version: int
    request_key: str
    created_at: str


# ---------- 文件锁 ----------


class _FileLock:
    """跨进程互斥。advisory lock —— 只在所有参与者都遵守时有效。

    诚实标注：POSIX 的 flock 在 NFSv3 上不可靠；Windows 的 msvcrt 区域锁
    是 per-handle 的，同进程第二个句柄也会被挡住（这正是我们要的）。
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: Optional[int] = None

    def acquire(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self._path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                # Windows 的区域锁要求锁一个已存在的字节范围。锁文件只用来占位，
                # 内容是什么无所谓——所以填一个 0 字节再锁第 0 字节。
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise SessionLockedError(f"会话已被另一个写入者占用：{self._path}") from exc
        self._fd = fd

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            # 释放失败不该掩盖真正的错误；进程退出时内核也会收回。
            pass
        finally:
            os.close(fd)


# ---------- 写入句柄 ----------


class SessionWriter:
    """一个会话的唯一写入者。实现 `session.EventSink` 协议。

    生命周期：attach 到 Session → 每次 append 写一行 → close 释放锁。
    """

    def __init__(
        self,
        log_path: Path,
        header: SessionHeader,
        *,
        existing: bool,
        fsync: bool = True,
    ) -> None:
        self._path = log_path
        self._header = header
        self._existing = existing
        self._fsync = fsync
        self._fh = None
        self._lock = _FileLock(log_path.with_name(LOCK_FILENAME))
        self.lines_written = 0

    @property
    def path(self) -> Path:
        return self._path

    @property
    def request_key(self) -> str:
        return self._header.request_key

    # -- 打开（惰性：create 之后不 append 就永远不产生文件） --

    def ensure_open(self) -> None:
        """主动物化句柄（含拿锁）。

        已有日志的 `open()` 必须立刻调用它：锁要在"写打开"的那一刻就拿，
        而不是等第一次 append。否则恢复后、第一次追加前，另一个进程
        可以合法地打开同一份日志——两条写入链就已经分叉了。
        """
        self._ensure_open()

    def _ensure_open(self) -> None:
        if self._fh is not None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)

        # 先拿锁再碰日志文件：锁文件是独立的，所以"日志还不存在"时也能锁。
        # 反过来的顺序会留下一个"文件已创建但没锁住"的窗口。
        self._lock.acquire()
        try:
            if self._existing:
                fh = open(self._path, "r+b")
                fh.seek(0, os.SEEK_END)
            else:
                # "xb" 排他创建：两个进程同时 create 同一个 id，第二个直接失败，
                # 而不是两个人都以为自己是第一个。
                try:
                    fh = open(self._path, "xb")
                except FileExistsError as exc:
                    raise SessionExistsError(f"会话已存在：{self._path}") from exc
                self._write_line(fh, self._header_line())
                self.lines_written += 1
        except BaseException:
            self._lock.release()
            raise

        self._fh = fh

    def _header_line(self) -> str:
        return json.dumps(
            {
                "kind": HEADER_KIND,
                "format_version": FORMAT_VERSION,
                "session_id": self._header.session_id,
                "request_key": self._header.request_key,
                "created_at": self._header.created_at,
                # 记下写它的运行时：出问题时"哪个版本写的"往往就是答案。
                "runtime": {
                    "app": "universal-agent",
                    "python": platform.python_version(),
                },
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    # -- 写入 --

    def append(self, event: SessionEvent) -> None:
        self._ensure_open()
        assert self._fh is not None
        self._write_line(self._fh, dumps_event(event))
        self.lines_written += 1

    def _write_line(self, fh, line: str) -> None:
        self._write_bytes(fh, (line + "\n").encode("utf-8"))

    def _write_bytes(self, fh, payload: bytes) -> None:
        start = fh.tell()
        try:
            fh.write(payload)
            fh.flush()
            if self._fsync:
                os.fsync(fh.fileno())
        except BaseException:
            # 回滚：要么整行在里面，要么整行都不在。半行会让下一次加载
            # 把它当 torn tail 丢掉——丢的是"已经报过成功"的数据。
            self._rollback(fh, start)
            raise

    def _rollback(self, fh, start: int) -> None:
        try:
            fh.seek(start)
            fh.truncate()
            fh.flush()
            if self._fsync:
                os.fsync(fh.fileno())
        except OSError:
            pass

    def truncate_to(self, offset: int) -> None:
        """丢弃 torn tail：把文件截到最后一个完整行的末尾。"""
        self._ensure_open()
        assert self._fh is not None
        self._fh.seek(offset)
        self._fh.truncate()
        self._fh.flush()
        if self._fsync:
            os.fsync(self._fh.fileno())
        self._fh.seek(0, os.SEEK_END)

    def close(self) -> None:
        fh, self._fh = self._fh, None
        if fh is not None:
            try:
                fh.flush()
                if self._fsync:
                    os.fsync(fh.fileno())
            except OSError:
                pass
            finally:
                fh.close()
        # 先关文件再放锁：反过来的话，放锁到关文件之间有一小段无锁写入窗口。
        self._lock.release()

    def __enter__(self) -> "SessionWriter":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


# ---------- 读取 ----------


def read_log(path: Path) -> tuple[SessionHeader, list[SessionEvent], int, bool]:
    """读取并校验一份日志。

    返回 (header, events, committed_bytes, torn)。
    committed_bytes 是最后一个**完整行**的末尾偏移——torn 时调用方据此截断。

    三种尾部情况要分清：
        最后一行没有换行符     → torn tail（崩溃的正常产物），丢弃并截断
        最后一行完整但 JSON 坏  → corruption（真损坏），拒绝
        seq 不连续             → corruption，拒绝
    """
    raw = path.read_bytes()
    if not raw:
        raise SessionCorruptionError(f"日志为空，连 header 都没有：{path}")

    nl = raw.find(b"\n")
    if nl < 0:
        # header 都没写完 = 这个会话从未成功建立过。没有可恢复的信息。
        raise SessionCorruptionError(f"header 行不完整：{path}")

    try:
        header_raw = json.loads(raw[:nl].decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SessionCorruptionError(f"header 无法解析：{exc}") from exc

    if header_raw.get("kind") != HEADER_KIND:
        raise SessionCorruptionError(
            f"第一行不是 {HEADER_KIND}，这不像会话日志：{header_raw.get('kind')!r}"
        )

    version = int(header_raw.get("format_version", -1))
    if version != FORMAT_VERSION:
        # 拒绝比"尽力解析"安全：字段语义可能已经变了，
        # 猜错的后果是重建出一个看起来正常、实际错误的会话。
        raise SessionUnsupportedError(
            f"日志格式版本 {version} 不被本版本支持（当前 {FORMAT_VERSION}）：{path}"
        )

    header = SessionHeader(
        session_id=str(header_raw.get("session_id", path.parent.name)),
        format_version=version,
        request_key=str(header_raw.get("request_key", "")),
        created_at=str(header_raw.get("created_at", "")),
    )

    events: list[SessionEvent] = []
    offset = nl + 1
    torn = False
    while offset < len(raw):
        next_nl = raw.find(b"\n", offset)
        if next_nl < 0:
            torn = True
            break
        line = raw[offset:next_nl].decode("utf-8", errors="strict")
        offset = next_nl + 1
        if not line.strip():
            continue
        try:
            event = loads_event(line)
        except UnsupportedEventError:
            raise
        except CodecError as exc:
            raise SessionCorruptionError(
                f"第 {len(events) + 1} 条事件损坏（完整行内的结构错误，不是 torn tail）：{exc}"
            ) from exc
        if event.seq != len(events):
            raise SessionCorruptionError(
                f"seq 断号：期望 {len(events)}，实际 {event.seq}。"
                "seq 是遮蔽区间的地址，断号会让压缩遮错位置，因此拒绝继续。"
            )
        events.append(event)

    return header, events, offset, torn


# ---------- 存储门面 ----------


class SessionStore:
    """一个根目录下的所有会话。

    目录结构（比 dsh 简化：不做 cwd 分层，也不做多代格式并存）：
        <root>/<session_id>/session.jsonl
        <root>/<session_id>/session.lock
    """

    def __init__(self, root: str | os.PathLike[str], fsync: bool = True) -> None:
        self.root = Path(root)
        self.fsync = fsync

    # -- 路径 --

    def session_dir(self, session_id: str) -> Path:
        if not _SAFE_ID.match(session_id):
            raise ValueError(
                f"非法会话 id：{session_id!r}（只允许字母数字下划线连字符，1~64 位）"
            )
        return self.root / session_id

    def log_path(self, session_id: str) -> Path:
        return self.session_dir(session_id) / LOG_FILENAME

    def exists(self, session_id: str) -> bool:
        return self.log_path(session_id).exists()

    # -- 创建 / 打开 --

    def create(self, session_id: Optional[str] = None) -> Session:
        """新建会话。**不写盘**——第一次 append 才物化。"""
        sid = session_id or uuid.uuid4().hex
        if self.exists(sid):
            raise SessionExistsError(f"会话已存在：{self.log_path(sid)}")
        header = SessionHeader(
            session_id=sid,
            format_version=FORMAT_VERSION,
            request_key=uuid.uuid4().hex[:16],
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        writer = SessionWriter(
            self.log_path(sid), header, existing=False, fsync=self.fsync
        )
        return Session(sink=writer, request_key=header.request_key)

    def open(self, session_id: str, repair: bool = True) -> Session:
        """加载已有会话，并默认修复崩溃留下的开口。

        repair=False 只用于"只想看看日志内容"的场景：那样不会补事件、
        也不会改文件，但拿到的 Session 里可能留着悬空的 turn，
        直接拿它继续对话会被 provider 拒绝（dangling tool call）。
        """
        path = self.log_path(session_id)
        if not path.exists():
            raise SessionNotFoundError(f"会话不存在：{path}")

        header, events, committed, torn = read_log(path)
        session = Session.restore(events, request_key=header.request_key or None)

        writer = SessionWriter(path, header, existing=True, fsync=self.fsync)
        # 立刻拿锁：这是"写打开"，不是"只读查看"。晚拿一秒，
        # 就多一秒别的进程也能成为写入者。
        writer.ensure_open()
        session.attach_sink(writer)

        if torn:
            # 先把半行截掉，再追加。否则新事件会接在半行后面，
            # 那一行永远解析不出来，等于把一条好数据焊死在垃圾上。
            writer.truncate_to(committed)

        if repair:
            session.repair_report = apply_interrupted_closers(session)

        return session

    def open_or_create(self, session_id: Optional[str] = None) -> Session:
        sid = session_id or uuid.uuid4().hex
        return self.open(sid) if self.exists(sid) else self.create(sid)

    # -- 列举 --

    def list_ids(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            child.name
            for child in self.root.iterdir()
            if child.is_dir() and (child / LOG_FILENAME).exists()
        )

    def iter_logs(self) -> Iterator[Path]:
        for sid in self.list_ids():
            yield self.log_path(sid)
