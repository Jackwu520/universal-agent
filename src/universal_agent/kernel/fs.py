"""共享文件落盘原语：跨域 store 与工作区文件写入的原子落盘统一实现。

CLEAN-02 收敛：event/heartbeat/notification/proactive/scheduler 五个 store
原先各自维护一份语义相同的 `_atomic_write_text`（临时文件 + `os.replace` +
Windows 占用重试），现统一到 kernel 汇点。tmp 名带 pid + 线程 id，取各版本中
最强的并发安全形态；单线程下无额外成本。

UA-STABLE-01（07-02）：新增字节级 `atomic_write_bytes` 共享原语，供工作区文件
写入（write_file / edit_file / apply_change / revert_change）复用同一套原子
落盘、权限保留与异常清理；`atomic_write_text` 行为保持兼容。

独立复核返工（R2）：
- 临时文件以 0o600 权限创建后再写入内容（敏感内容不落宽权限临时文件）；替换前
  才 chmod 成目标既有权限位。
- 清理只读临时文件前先恢复写权限，避免 Windows 上删除只读副本失败遗留 tmp。
- 提交前可校验目标期望版本（sha256 / 必须不存在），关闭"版本判断 → 实际替换"
  之间的并发修改窗口；不匹配抛 `FileChangedDuringWrite`。
- 拆出 `prepare_atomic_write` / `commit_atomic_write` / `discard_prepared_write`，
  让调用方把"准备（线程 IO）"与"提交替换（同步、不可被取消打断）"分开，
  取消只可能发生在准备阶段（目标未被触碰）。
"""

from __future__ import annotations

import hashlib
import os
import stat
import threading
import time
import uuid
from pathlib import Path


class FileChangedDuringWrite(OSError):
    """提交替换前发现目标与期望版本不一致（被其他写入者修改/创建/删除）。"""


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


def _create_private_tmp(path: Path) -> Path:
    """以 0o600 权限创建唯一临时文件（不写入任何内容）。"""
    tmp = path.with_name(
        f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
    )
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    return tmp


def discard_prepared_write(tmp: Path) -> None:
    """删除尚未提交的临时文件；只读临时文件先恢复写权限再删（Windows 必需）。"""
    try:
        try:
            os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        tmp.unlink(missing_ok=True)
    except OSError:
        pass


def prepare_atomic_write(path: Path, data: bytes) -> Path:
    """准备阶段（可在工作线程执行）：建父目录、0o600 临时文件写入数据。

    此时目标文件尚未被触碰；返回待提交的临时文件路径。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _create_private_tmp(path)
    try:
        tmp.write_bytes(data)
    except BaseException:
        discard_prepared_write(tmp)
        raise
    return tmp


def commit_atomic_write(
    tmp: Path,
    path: Path,
    *,
    expected_sha256: str | None = None,
    expect_absent: bool = False,
) -> None:
    """提交阶段（同步执行，不应被取消打断）：版本校验 → chmod 权限 → replace。

    - `expect_absent=True`：要求目标此刻仍不存在，否则抛 `FileChangedDuringWrite`。
    - `expected_sha256` 非空：要求目标此刻仍存在且内容 sha256 一致，否则抛
      `FileChangedDuringWrite`（调用方据此报并发修改冲突并丢弃临时文件）。
    - 目标已存在时把临时文件 chmod 成其原有权限位再替换。
    """
    existing_mode: int | None
    try:
        existing_mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        existing_mode = None
    if expect_absent and existing_mode is not None:
        raise FileChangedDuringWrite(f"{path} appeared before commit")
    if expected_sha256 is not None:
        if existing_mode is None:
            raise FileChangedDuringWrite(f"{path} disappeared before commit")
        try:
            current = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            raise FileChangedDuringWrite(f"cannot re-read {path} before commit: {exc}") from exc
        if current != expected_sha256:
            raise FileChangedDuringWrite(f"{path} changed before commit")
    if existing_mode is not None:
        os.chmod(tmp, existing_mode)
    _replace_with_retry(tmp, path)


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    expected_sha256: str | None = None,
    expect_absent: bool = False,
) -> None:
    """临时文件 + `os.replace` 原子写入字节；失败时清理临时文件且不改目标。

    - 父目录不存在则创建；临时文件先以 0o600 创建并写入，提交前才 chmod 成
      目标既有权限位（目标不存在则保留 0o600）。
    - 替换成功前目标文件始终完整（旧内容可读）；失败（写入失败、chmod 失败、
      替换重试耗尽、版本冲突、被取消等）清理同目录临时文件后原样抛出。
    - 可选版本校验（见 `commit_atomic_write`）。
    """
    tmp = prepare_atomic_write(path, data)
    try:
        commit_atomic_write(tmp, path, expected_sha256=expected_sha256, expect_absent=expect_absent)
    except BaseException:
        discard_prepared_write(tmp)
        raise


def atomic_write_text(path: Path, text: str) -> None:
    """临时文件 + `os.replace` 原子落盘；Windows 上目标被短暂占用时有界重试。

    目标目录不存在则先创建。重试 10 次（每次间隔递增 10ms）避免杀毒/索引/
    外部读取方的瞬时读写竞争被误判为持久化失败；重试耗尽后写失败照常抛出。
    临时文件先以 0o600 创建再写入内容（R2-3），目标已存在时替换前恢复其既有权限位；
    保持既有文本写入行为兼容（UTF-8 文本写入路径不变）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _create_private_tmp(path)
    try:
        tmp.write_text(text, encoding="utf-8")
        try:
            existing_mode: int | None = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            existing_mode = None
        if existing_mode is not None:
            os.chmod(tmp, existing_mode)
        _replace_with_retry(tmp, path)
    except BaseException:
        discard_prepared_write(tmp)
        raise


__all__ = [
    "FileChangedDuringWrite",
    "atomic_write_bytes",
    "atomic_write_text",
    "commit_atomic_write",
    "discard_prepared_write",
    "prepare_atomic_write",
]
