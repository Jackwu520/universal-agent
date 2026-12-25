"""共享文件落盘原语：跨域 store 与工作区文件写入的原子落盘统一实现。

CLEAN-02 收敛：event/heartbeat/notification/proactive/scheduler 五个 store
原先各自维护一份语义相同的 `_atomic_write_text`（临时文件 + `os.replace` +
Windows 占用重试），现统一到 kernel 汇点。tmp 名带 pid + 线程 id，取各版本中
最强的并发安全形态；单线程下无额外成本。

UA-STABLE-01（07-02）：新增字节级 `atomic_write_bytes` 共享原语，供工作区文件
写入（write_file / edit_file / apply_change / revert_change）复用同一套原子
落盘、权限保留与异常清理；`atomic_write_text` 行为保持兼容。
"""

from __future__ import annotations

import os
import stat
import threading
import time
import uuid
from pathlib import Path


def _replace_with_retry(tmp: Path, path: Path) -> None:
    """`os.replace` 在 Windows 上目标被短暂占用时重试；重试耗尽照常抛出。"""
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.01 * (attempt + 1))


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """临时文件 + `os.replace` 原子写入字节；失败时清理临时文件且不改目标。

    - 父目录不存在则创建。
    - 目标已存在时保留其权限位：临时文件先 `chmod` 成原 mode 再替换。
    - 替换成功前目标文件始终完整（旧内容可读）；失败（写入失败、chmod 失败、
      替换重试耗尽、被取消等）清理同目录临时文件后原样抛出。
    - 临时文件名带 pid + 线程 id + 随机后缀，避免并发写同一目标时互相踩 tmp。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode: int | None = None
    try:
        existing_mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        existing_mode = None
    tmp = path.with_name(
        f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
    )
    try:
        tmp.write_bytes(data)
        if existing_mode is not None:
            os.chmod(tmp, existing_mode)
        _replace_with_retry(tmp, path)
    except BaseException:
        # 替换成功前任何失败都不能留下半截临时文件；目标文件在 replace 前未被触碰。
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str) -> None:
    """临时文件 + `os.replace` 原子落盘；Windows 上目标被短暂占用时有界重试。

    目标目录不存在则先创建。重试 10 次（每次间隔递增 10ms）避免杀毒/索引/
    外部读取方的瞬时读写竞争被误判为持久化失败；重试耗尽后写失败照常抛出。
    保持既有文本写入行为兼容（UTF-8 文本写入路径不变）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        _replace_with_retry(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


__all__ = ["atomic_write_bytes", "atomic_write_text"]
