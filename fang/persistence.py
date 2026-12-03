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

    def release(self)->None:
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


















