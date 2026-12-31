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

第二次独立复核返工（R6）：
- 带版本条件时，`_replace_with_retry` 在**每次** `os.replace` 尝试（含 Windows
  占用重试）前都重新校验 `expected_sha256` / `expect_absent` 并恢复目标当前权限位；
  重试等待期间目标被外部修改、删除、删除后重建，或 `expect_absent` 下被创建，
  立即抛 `FileChangedDuringWrite` 终止，不再继续重试覆盖外部改动。
- 版本校验与 `os.replace` 之间仍非原子（无锁），该固有竞态窗口见
  `commit_atomic_write` 文档说明；无版本条件的调用保持原有兼容行为。
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any, TypedDict, Unpack


class CommitChecks(TypedDict, total=False):
    """调用方可在每次实际替换前同步复检，并将其锁保持到该次替换结束。"""

    replace_guard: Callable[[Path], AbstractContextManager[None]]


class FileChangedDuringWrite(OSError):
    """提交替换前发现目标与期望版本不一致（被其他写入者修改/创建/删除）。"""


def _verify_expected_version(
    path: Path,
    *,
    expected_sha256: str | None = None,
    expect_absent: bool = False,
) -> int | None:
    """校验目标此刻仍匹配期望版本；返回目标当前权限位（不存在返回 None）。

    - `expect_absent=True` 且目标存在：抛 `FileChangedDuringWrite`。
    - `expected_sha256` 非空且目标不存在 / 读取失败 / 摘要不一致：抛
      `FileChangedDuringWrite`。
    """
    try:
        existing_mode: int | None = stat.S_IMODE(path.stat().st_mode)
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
    return existing_mode


def _replace_with_retry(
    tmp: Path,
    path: Path,
    *,
    expected_sha256: str | None = None,
    expect_absent: bool = False,
    replace_guard: Callable[[Path], AbstractContextManager[None]] | None = None,
) -> None:
    """`os.replace` 在 Windows 上目标被短暂占用时重试；重试耗尽照常抛出。

    R6：带版本条件（`expected_sha256` 或 `expect_absent`）时，每次替换尝试前都重新
    校验目标期望版本，并把临时文件 chmod 成目标此刻的权限位；占用重试期间目标被
    外部修改/删除/重建（或 `expect_absent` 下被创建）立即抛 `FileChangedDuringWrite`
    终止，不再覆盖外部改动。校验与 `os.replace` 之间仍非原子，见
    `commit_atomic_write` 的并发限制说明。无版本条件的调用保持原有重试行为。
    """
    versioned = expected_sha256 is not None or expect_absent
    for attempt in range(10):
        if versioned:
            existing_mode = _verify_expected_version(
                path, expected_sha256=expected_sha256, expect_absent=expect_absent
            )
            if existing_mode is not None:
                os.chmod(tmp, existing_mode)
        # 只有 replace 自身的短时占用可重试。守卫拒绝立即退出，退避时不持锁。
        with replace_guard(path) if replace_guard is not None else nullcontext():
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
    **checks: Unpack[CommitChecks],
) -> None:
    """提交阶段（同步执行，不应被取消打断）：版本校验 → chmod 权限 → replace。

    - `expect_absent=True`：要求目标此刻仍不存在，否则抛 `FileChangedDuringWrite`；
      占用重试期间目标被创建同样在下次尝试前被检测并拒绝。
    - `expected_sha256` 非空：要求目标此刻仍存在且内容 sha256 一致，否则抛
      `FileChangedDuringWrite`（调用方据此报并发修改冲突并丢弃临时文件）；占用
      重试期间目标被修改、删除或删除后重建，同样在每次重试前重新检测并拒绝。
    - 目标已存在时把临时文件 chmod 成其当前权限位再替换。
    - 无版本条件（`expected_sha256 is None and not expect_absent`）保持原有行为：
      只校验一次目标权限位，不重新读目标内容。
    - 并发限制（R6）：版本校验（stat / read_bytes）与随后 `os.replace` 是两次独立
      系统调用，中间仍存在"校验通过后、替换完成前"被外部改写的固有竞态窗口，本
      原语不提供锁或文件系统事务，无法完全消除该窗口；R6 关闭的是"只在首次替换前
      校验一次、随后占用重试等待期间外部改动被覆盖"的窗口。
    """
    versioned = expected_sha256 is not None or expect_absent
    if not versioned:
        try:
            existing_mode: int | None = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            existing_mode = None
        if existing_mode is not None:
            os.chmod(tmp, existing_mode)
    _replace_with_retry(
        tmp, path, expected_sha256=expected_sha256, expect_absent=expect_absent, **checks
    )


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


def atomic_write_text(path: Path, text: str, *, durable: bool = False) -> None:
    """临时文件 + `os.replace` 原子落盘；Windows 上目标被短暂占用时有界重试。

    目标目录不存在则先创建。重试 10 次（每次间隔递增 10ms）避免杀毒/索引/
    外部读取方的瞬时读写竞争被误判为持久化失败；重试耗尽后写失败照常抛出。
    临时文件先以 0o600 创建再写入内容（R2-3），目标已存在时替换前恢复其既有权限位；
    保持既有文本写入行为兼容（UTF-8 文本写入路径不变）。无版本条件，重试前不重新
    校验目标内容（原有兼容调用行为不变，R6）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _create_private_tmp(path)
    try:
        if durable:
            with tmp.open("w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
        else:
            tmp.write_text(text, encoding="utf-8")
        commit_atomic_write(tmp, path)
        # POSIX 还需同步目录项。Windows 没有等价的可移植目录 fsync。
        if durable and os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except BaseException:
        discard_prepared_write(tmp)
        raise


def content_addressed_path(
    directory: Path,
    digest: str,
    *,
    prefix: str,
    suffix: str,
    boundary_error: Callable[[Path], Exception],
) -> Path:
    """内容哈希命名的目标路径（`<prefix>-<sha256[:16]><suffix>`），并校验父目录边界。

    `directory` 应为已 resolve 的目录；目标必须落在它的直接子级，否则用调用方
    提供的 `boundary_error` 构造业务异常（保留各层错误类型与文案）。
    """
    directory.mkdir(parents=True, exist_ok=True)
    target = (directory / f"{prefix}-{digest[:16]}{suffix}").resolve()
    if target.parent != directory:
        raise boundary_error(target)
    return target


def store_content_addressed(
    directory: Path,
    data: bytes,
    *,
    prefix: str,
    suffix: str,
    boundary_error: Callable[[Path], Exception],
    verify_size: bool = True,
) -> tuple[Path, str]:
    """内容哈希命名 + 原子落盘，返回 `(目标路径, 完整 sha256)`。

    `verify_size=True` 时既有同名文件大小一致则跳过写入；否则仅按存在性跳过
    （保持各调用方原有去重语义）。
    """
    digest = hashlib.sha256(data).hexdigest()
    target = content_addressed_path(
        directory,
        digest,
        prefix=prefix,
        suffix=suffix,
        boundary_error=boundary_error,
    )
    if verify_size:
        if not (target.exists() and target.stat().st_size == len(data)):
            atomic_write_bytes(target, data)
    elif not target.exists():
        atomic_write_bytes(target, data)
    return target, digest


def read_json_array(
    path: Path,
    *,
    label: str,
    error: Callable[[str], Exception],
) -> list[Any]:
    """读取 UTF-8 JSON 数组文件；空白文件按空数组处理，失败用 `error` 构造业务异常。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise error(f"cannot read {label} file {path}: {exc}") from exc
    if not text.strip():
        return []
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise error(f"{label} file is not valid JSON: {path}") from exc
    if not isinstance(raw, list):
        raise error(f"{label} file must be a JSON array: {path}")
    return raw


def norm_workspace(raw: str | None) -> str | None:
    """规范化工作区路径（同工作区判定唯一口径）：空/无效 → None；resolve 后按平台统一大小写。

    R-04 收敛：bootstrap/application.py 与 session/tools.py 原先各持一份逐行相同的
    `_norm_workspace`，现统一到 kernel 汇点。`None`/空白/解析失败（OSError、RuntimeError、
    ValueError）→ None；成功返回 `os.path.normcase(str(resolved))`。
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        resolved = Path(text).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return os.path.normcase(str(resolved))


__all__ = [
    "FileChangedDuringWrite",
    "atomic_write_bytes",
    "atomic_write_text",
    "commit_atomic_write",
    "content_addressed_path",
    "discard_prepared_write",
    "norm_workspace",
    "prepare_atomic_write",
    "read_json_array",
    "store_content_addressed",
]
