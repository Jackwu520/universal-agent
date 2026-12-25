"""B2（UA-STABLE-01 / 07-03 + 07-04）会话日志落盘耐久性回归测试。

覆盖：
- flush 写入失败时保留缓冲供重试，不得先清空缓冲丢事件；
- flush 成功后才移除对应缓冲，且只移除本次已写前缀（期间追加的新事件保留）；
- 同一会话并发 flush 串行化，文件内 seq 顺序无重复无缺口；
- 异步取消时后台写线程仍在执行：后续 flush 等其结束、不并发写、不重复写；
- 部分写入失败/磁盘写入失败回滚尾部，重试不产生重复事件或 seq 缺口；
- torn-tail 恢复保留全部完整有效事件，且不盲目截断删除其他写入者追加的事件。
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from universal_agent.kernel.errors import ErrorCode, SessionError
from universal_agent.kernel.ids import SessionId
from universal_agent.session.events import SessionEvent, SessionEventType
from universal_agent.session.store import JsonlStore


def _event(seq: int, text: str = "x") -> SessionEvent:
    return SessionEvent(
        seq=seq,
        ts=datetime.now(UTC),
        type=SessionEventType.USER_MESSAGE,
        data={"message": {"role": "user", "content": [{"type": "text", "text": text}]}},
    )


def _init(tmp_path: Path) -> tuple[JsonlStore, SessionId, Path]:
    store = JsonlStore(tmp_path / "runs")
    sid = SessionId("s1")
    store.session_dir(sid).mkdir(parents=True, exist_ok=True)
    path = store.log_path(sid)
    path.touch()
    return store, sid, path


def _event_line(event: SessionEvent) -> bytes:
    return (json.dumps(event.model_dump(mode="json")) + "\n").encode("utf-8")


async def test_flush_write_failure_keeps_buffer_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, sid, path = _init(tmp_path)
    original = store._write_sync
    state = {"failed": False}

    def flaky_write_sync(session_id: SessionId, payload: bytes, durable: bool) -> None:
        if not state["failed"]:
            state["failed"] = True
            raise OSError("simulated disk failure")
        original(session_id, payload, durable)

    monkeypatch.setattr(store, "_write_sync", flaky_write_sync)
    store.append(sid, _event(0))

    with pytest.raises(OSError):
        await store.flush(sid)

    # 失败后缓冲必须保留：重试要把事件真正写入，而不是静默丢失。
    await store.flush(sid)
    events = await store.load(sid)
    assert [event.seq for event in events] == [0]
    assert path.read_text(encoding="utf-8").count("\n") == 1


async def test_append_during_flush_is_written_next_without_duplication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, sid, path = _init(tmp_path)
    original = store._write_sync
    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def blocking_write_sync(session_id: SessionId, payload: bytes, durable: bool) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test release timeout")
        original(session_id, payload, durable)

    monkeypatch.setattr(store, "_write_sync", blocking_write_sync)
    store.append(sid, _event(0))
    flush_task = asyncio.create_task(store.flush(sid))
    assert await asyncio.to_thread(entered.wait, 5)

    store.append(sid, _event(1))
    release.set()
    await asyncio.wait_for(flush_task, 5)

    # 第一次 flush 只写了它快照到的事件 0；事件 1 仍在缓冲里等下一次 flush。
    assert [event.seq for event in await store.load(sid)] == [0]
    await store.flush(sid)
    assert [event.seq for event in await store.load(sid)] == [0, 1]
    assert path.read_text(encoding="utf-8").count("\n") == 2


async def test_concurrent_flushes_same_session_are_serialized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, sid, path = _init(tmp_path)
    original = store._write_sync
    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def blocking_write_sync(session_id: SessionId, payload: bytes, durable: bool) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test release timeout")
        original(session_id, payload, durable)

    monkeypatch.setattr(store, "_write_sync", blocking_write_sync)
    store.append(sid, _event(0))
    first = asyncio.create_task(store.flush(sid))
    assert await asyncio.to_thread(entered.wait, 5)

    store.append(sid, _event(1))
    second = asyncio.create_task(store.flush(sid))
    # 若未串行化，第二个 flush 会在这里抢先写盘，导致文件内事件乱序。
    await asyncio.sleep(0.1)
    release.set()
    await asyncio.wait_for(asyncio.gather(first, second), 5)

    events = await store.load(sid)
    assert [event.seq for event in events] == [0, 1]
    assert path.read_text(encoding="utf-8").count("\n") == 2


async def test_cancelled_flush_with_running_write_thread_does_not_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, sid, path = _init(tmp_path)
    original = store._write_sync
    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def blocking_write_sync(session_id: SessionId, payload: bytes, durable: bool) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test release timeout")
        original(session_id, payload, durable)

    monkeypatch.setattr(store, "_write_sync", blocking_write_sync)
    store.append(sid, _event(0))
    first = asyncio.create_task(store.flush(sid))
    assert await asyncio.to_thread(entered.wait, 5)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    # 取消返回时后台线程仍在执行：追加新事件并立即重试 flush。
    store.append(sid, _event(1))
    retry = asyncio.create_task(store.flush(sid))
    await asyncio.sleep(0.1)
    release.set()
    await asyncio.wait_for(retry, 5)

    events = await store.load(sid)
    assert [event.seq for event in events] == [0, 1]
    assert path.read_text(encoding="utf-8").count("\n") == 2


async def test_cancelled_flush_background_failure_keeps_buffer_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, sid, path = _init(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def fail_first(session_id: SessionId, payload: bytes, durable: bool) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test release timeout")
            raise OSError("simulated background write failure")
        with path.open("ab") as handle:
            handle.write(payload)
            handle.flush()

    monkeypatch.setattr(store, "_write_sync", fail_first)
    store.append(sid, _event(0))
    first = asyncio.create_task(store.flush(sid))
    assert await asyncio.to_thread(entered.wait, 5)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    await asyncio.sleep(0.1)

    # 后台线程最终失败：缓冲未被移除，重试必须补写且只写一次。
    await asyncio.wait_for(store.flush(sid), 5)
    events = await store.load(sid)
    assert [event.seq for event in events] == [0]
    assert path.read_text(encoding="utf-8").count("\n") == 1


async def test_partial_write_failure_rolls_back_and_retry_no_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, sid, path = _init(tmp_path)
    store.append(sid, _event(0))
    original_open = Path.open
    partial_used = {"done": False}

    class _PartialWriter:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def __enter__(self) -> _PartialWriter:
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
            self._inner.close()  # type: ignore[attr-defined]
            return False

        def write(self, data: bytes) -> int:
            if not partial_used["done"]:
                partial_used["done"] = True
                self._inner.write(data[: max(1, len(data) // 2)])  # type: ignore[attr-defined]
                self._inner.flush()  # type: ignore[attr-defined]
                raise OSError("simulated partial write failure")
            return self._inner.write(data)  # type: ignore[attr-defined,no-any-return]

        def flush(self) -> None:
            self._inner.flush()  # type: ignore[attr-defined]

        def fileno(self) -> int:
            return self._inner.fileno()  # type: ignore[attr-defined,no-any-return]

    def patched_open(self: Path, mode: str = "r", *args: object, **kwargs: object) -> object:
        handle = original_open(self, mode, *args, **kwargs)
        if self == path and "a" in mode and not partial_used["done"]:
            return _PartialWriter(handle)
        return handle

    monkeypatch.setattr(Path, "open", patched_open)

    with pytest.raises(OSError):
        await store.flush(sid)

    # 失败写入的半行被回滚，原文件恢复到本次写入前状态（空）。
    assert path.stat().st_size == 0
    await store.flush(sid)
    events = await store.load(sid)
    assert [event.seq for event in events] == [0]
    assert path.read_text(encoding="utf-8").count("\n") == 1


async def test_flush_durable_fsyncs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, sid, _ = _init(tmp_path)
    fsync_calls: list[int] = []
    original_fsync = os.fsync

    def record_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        original_fsync(fd)

    monkeypatch.setattr(os, "fsync", record_fsync)
    store.append(sid, _event(0))
    await store.flush(sid, durable=True)
    assert fsync_calls


async def test_torn_tail_recovery_keeps_all_valid_events_and_truncates_tail(
    tmp_path: Path,
) -> None:
    store, sid, path = _init(tmp_path)
    for seq in range(3):
        store.append(sid, _event(seq))
    await store.flush(sid)
    good = path.read_bytes()
    path.write_bytes(good + b'{"seq":3,"ts":"2026-01-01T00:00:00Z","type":"user/mess')

    events = await store.load(sid)
    assert [event.seq for event in events] == [0, 1, 2]
    assert path.read_bytes() == good


async def test_torn_tail_truncation_does_not_delete_concurrently_appended_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, sid, path = _init(tmp_path)
    store.append(sid, _event(0))
    await store.flush(sid)
    # torn tail 以换行结束（损坏的最后一行），另一种写入者随后成功追加了一条完整事件。
    path.write_bytes(path.read_bytes() + b'{"seq":1,"ts":"2026-01-01T00:00:00Z","type":"user/mes\n')
    snapshot_size = path.stat().st_size
    appended_lines = _event_line(_event(1, "from other writer"))
    original_read_bytes = Path.read_bytes
    injected = {"done": False}

    def patched_read_bytes(self: Path) -> bytes:
        data = original_read_bytes(self)
        if self == path and not injected["done"]:
            injected["done"] = True
            # 模拟另一写入者在 load 读完快照后、截断前成功追加完整事件。
            with original_read_open(self, "ab") as handle:
                handle.write(appended_lines)
                handle.flush()
        return data

    original_read_open = Path.open
    monkeypatch.setattr(Path, "read_bytes", patched_read_bytes)

    events = await store.load(sid)
    assert [event.seq for event in events] == [0]

    raw_after = original_read_bytes(path)
    # 不得用旧快照前缀覆盖文件：另一写入者追加的完整事件必须保留。
    assert raw_after.endswith(appended_lines)
    assert len(raw_after) == snapshot_size + len(appended_lines)


# —— 独立复核返工 R1（07-03 / 07-04）——


async def test_uncertain_fsync_and_rollback_failure_retry_no_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-01：fsync 失败且 ftruncate 回滚失败 → 显式失败保住原始异常；重试不得重复追加。"""
    store, sid, path = _init(tmp_path)
    state = {"fail_fsync": True, "fail_truncate": True}
    original_fsync = os.fsync
    original_ftruncate = os.ftruncate

    def flaky_fsync(fd: int) -> None:
        if state["fail_fsync"]:
            raise OSError("fsync boom")
        original_fsync(fd)

    def flaky_ftruncate(fd: int, length: int) -> None:
        if state["fail_truncate"]:
            raise OSError("ftruncate boom")
        original_ftruncate(fd, length)

    monkeypatch.setattr(os, "fsync", flaky_fsync)
    monkeypatch.setattr(os, "ftruncate", flaky_ftruncate)
    store.append(sid, _event(0))

    with pytest.raises(SessionError) as excinfo:
        await store.flush(sid, durable=True)

    # 显式失败，且原始异常信息完整保留（消息 + cause 链）。
    assert "fsync boom" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, OSError)
    assert "fsync boom" in str(excinfo.value.__cause__)

    # 恢复环境后重试：磁盘已完整写入的 seq=0 不得被再次追加。
    state["fail_fsync"] = False
    state["fail_truncate"] = False
    await store.flush(sid, durable=True)
    raw_lines = path.read_bytes().splitlines()
    assert len(raw_lines) == 1
    events = await store.load(sid)
    assert [event.seq for event in events] == [0]


async def test_append_after_missing_trailing_newline_preserves_history(tmp_path: Path) -> None:
    """R1-02：最后一条完整 JSON 缺尾部换行时，追加后必须保留历史并保持连续 seq。"""
    store, sid, path = _init(tmp_path)
    store.append(sid, _event(0))
    await store.flush(sid)
    raw = path.read_bytes()
    assert raw.endswith(b"\n")
    path.write_bytes(raw.rstrip(b"\n"))

    # 缺尾换行的完整记录仍可正常读取。
    assert [event.seq for event in await store.load(sid)] == [0]

    store.append(sid, _event(1))
    await store.flush(sid)
    events = await store.load(sid)
    assert [event.seq for event in events] == [0, 1]
    text = path.read_text(encoding="utf-8")
    assert len(text.splitlines()) == 2
    assert text.endswith("\n")


async def test_torn_tail_with_incomplete_utf8_recovers_and_allows_append(tmp_path: Path) -> None:
    """R1-03：损坏尾部含不完整多字节 UTF-8 时应识别为 torn tail，保留完整事件并可继续追加。"""
    store, sid, path = _init(tmp_path)
    for seq in (0, 1):
        store.append(sid, _event(seq))
    await store.flush(sid)
    good = path.read_bytes()
    # 未完成 JSON，且末尾是未写完的中文 UTF-8 字节（"中" = e4 b8 ad 只写前两字节）。
    path.write_bytes(
        good
        + b'{"seq":2,"ts":"2026-01-01T00:00:00Z","type":"user/message",'
        + b'"data":{"message":{"role":"user","content":[{"type":"text","text":"\xe4\xb8'
    )

    events = await store.load(sid)
    assert [event.seq for event in events] == [0, 1]
    assert path.read_bytes() == good

    store.append(sid, _event(2))
    await store.flush(sid)
    reloaded = await store.load(sid)
    assert [event.seq for event in reloaded] == [0, 1, 2]


async def test_mid_file_invalid_utf8_is_corrupt_and_not_truncated(tmp_path: Path) -> None:
    """R1-03：中间行的非法 UTF-8 是损坏而非 torn tail，不得被自动截断删除。"""
    store, sid, path = _init(tmp_path)
    store.append(sid, _event(0))
    await store.flush(sid)
    corrupt_mid = (
        b'{"seq":1,"ts":"2026-01-01T00:00:00Z","type":"user/message","data":{"x":"\xff"}}\n'
    )
    tail_valid = _event_line(_event(1, "after"))
    path.write_bytes(path.read_bytes() + corrupt_mid + tail_valid)
    before = path.read_bytes()

    with pytest.raises(SessionError) as excinfo:
        await store.load(sid)
    assert excinfo.value.code == ErrorCode.SESSION_CORRUPT
    assert path.read_bytes() == before


async def test_unresolved_torn_tail_blocks_append_until_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-04：torn tail 截断失败时 load 仍返回有效事件，但后续追加必须显式失败。"""
    store, sid, path = _init(tmp_path)
    store.append(sid, _event(0))
    await store.flush(sid)
    good = path.read_bytes()
    torn = good + b'{"seq":1,"ts":"2026-01-01T00:00:00Z","type":"user/mess'
    path.write_bytes(torn)

    original_truncate = JsonlStore._truncate_torn_tail
    state = {"allow": False}

    def flaky_truncate(p: Path, snapshot_raw: bytes, good_end: int) -> bool:
        if not state["allow"]:
            return False
        return original_truncate(p, snapshot_raw, good_end)

    monkeypatch.setattr(JsonlStore, "_truncate_torn_tail", staticmethod(flaky_truncate))

    assert [event.seq for event in await store.load(sid)] == [0]
    assert path.read_bytes() == torn

    store.append(sid, _event(1))
    with pytest.raises(SessionError) as excinfo:
        await store.flush(sid)
    assert excinfo.value.code == ErrorCode.SESSION_CORRUPT
    # 修复未成功前不得追加任何字节造成二次损坏。
    assert path.read_bytes() == torn

    # 修复可用后，再次 flush 能安全截断 torn tail 并写入新事件。
    state["allow"] = True
    await store.flush(sid)
    events = await store.load(sid)
    assert [event.seq for event in events] == [0, 1]


async def test_unresolved_torn_tail_with_foreign_append_refuses_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-04：截断失败且文件已被其他写入者改动时，仍拒绝追加且不删除他方事件。"""
    store, sid, path = _init(tmp_path)
    store.append(sid, _event(0))
    await store.flush(sid)
    torn = path.read_bytes() + b'{"seq":1,"ts":"2026-01-01T00:00:00Z","type":"user/mess'
    path.write_bytes(torn)

    original_truncate = JsonlStore._truncate_torn_tail
    state = {"allow": False}

    def flaky_truncate(p: Path, snapshot_raw: bytes, good_end: int) -> bool:
        if not state["allow"]:
            return False
        return original_truncate(p, snapshot_raw, good_end)

    monkeypatch.setattr(JsonlStore, "_truncate_torn_tail", staticmethod(flaky_truncate))
    assert [event.seq for event in await store.load(sid)] == [0]

    # 另一写入者追加了一条完整事件：此时旧快照不再匹配。
    other_line = _event_line(_event(1, "from other writer"))
    with path.open("ab") as handle:
        handle.write(other_line)
        handle.flush()
    after_foreign = path.read_bytes()
    state["allow"] = True

    store.append(sid, _event(1))
    with pytest.raises(SessionError):
        await store.flush(sid)
    assert path.read_bytes() == after_foreign


# —— 第二次独立复核返工 R5（07-03 / 07-04）——


def _fail_fsync_and_truncate(monkeypatch: pytest.MonkeyPatch, state: dict[str, bool]) -> None:
    original_fsync = os.fsync
    original_ftruncate = os.ftruncate

    def flaky_fsync(fd: int) -> None:
        if state["fail_fsync"]:
            raise OSError("fsync boom")
        original_fsync(fd)

    def flaky_ftruncate(fd: int, length: int) -> None:
        if state["fail_truncate"]:
            raise OSError("ftruncate boom")
        original_ftruncate(fd, length)

    monkeypatch.setattr(os, "fsync", flaky_fsync)
    monkeypatch.setattr(os, "ftruncate", flaky_ftruncate)


async def test_pending_append_then_one_new_event_persists_after_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-1：旧事件已完整落盘但结果不确定后新增 1 条事件，重试必须落盘为 [0,1]。"""
    store, sid, path = _init(tmp_path)
    state = {"fail_fsync": True, "fail_truncate": True}
    _fail_fsync_and_truncate(monkeypatch, state)
    store.append(sid, _event(0))

    with pytest.raises(SessionError):
        await store.flush(sid, durable=True)
    assert len(path.read_bytes().splitlines()) == 1
    assert [event.seq for event in await store.load(sid)] == [0]

    # 恢复文件系统后向同一缓冲区追加 seq=1，再次 flush。
    state["fail_fsync"] = False
    state["fail_truncate"] = False
    store.append(sid, _event(1))
    await store.flush(sid, durable=True)

    raw_lines = path.read_bytes().splitlines()
    assert len(raw_lines) == 2
    assert [event.seq for event in await store.load(sid)] == [0, 1]

    # 模拟重启（新实例、同一数据目录）后重读完整顺序，无重复无缺口。
    restarted = JsonlStore(tmp_path / "runs")
    assert [event.seq for event in await restarted.load(sid)] == [0, 1]
    assert len(path.read_bytes().splitlines()) == 2


async def test_pending_append_then_multiple_new_events_persist_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-2：未决写入后新增多条事件，重试后必须完整落盘且顺序连续。"""
    store, sid, path = _init(tmp_path)
    state = {"fail_fsync": True, "fail_truncate": True}
    _fail_fsync_and_truncate(monkeypatch, state)
    store.append(sid, _event(0))

    with pytest.raises(SessionError):
        await store.flush(sid, durable=True)

    state["fail_fsync"] = False
    state["fail_truncate"] = False
    for seq in (1, 2, 3):
        store.append(sid, _event(seq))
    await store.flush(sid, durable=True)

    assert [event.seq for event in await store.load(sid)] == [0, 1, 2, 3]
    assert len(path.read_bytes().splitlines()) == 4
    restarted = JsonlStore(tmp_path / "runs")
    assert [event.seq for event in await restarted.load(sid)] == [0, 1, 2, 3]


async def test_pending_append_retry_failure_keeps_new_event_for_next_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-3：未决写入后新增事件在重试中再次写入失败，不得移出缓冲区或重复落盘。"""
    store, sid, path = _init(tmp_path)
    state = {"fail_fsync": True, "fail_truncate": True}
    _fail_fsync_and_truncate(monkeypatch, state)
    store.append(sid, _event(0))
    with pytest.raises(SessionError):
        await store.flush(sid, durable=True)
    assert len(path.read_bytes().splitlines()) == 1

    # 重试时在打开文件阶段再次失败：新增事件未落盘，必须仍在缓冲区。
    state["fail_fsync"] = False
    state["fail_truncate"] = False
    store.append(sid, _event(1))
    original_open = Path.open
    fail_append = {"on": True}

    def flaky_open(self: Path, mode: str = "r", *args: object, **kwargs: object) -> object:
        if self == path and "a" in mode and fail_append["on"]:
            fail_append["on"] = False
            raise OSError("simulated append open failure")
        return original_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky_open)
    with pytest.raises(OSError, match="append open failure"):
        await store.flush(sid, durable=True)
    assert len(store._buffers[sid]) == 2
    assert len(path.read_bytes().splitlines()) == 1
    assert [event.seq for event in await store.load(sid)] == [0]

    # 恢复后重试：已落盘的 seq=0 不得重复追加，未落盘的 seq=1 必须落盘。
    await store.flush(sid, durable=True)
    assert [event.seq for event in await store.load(sid)] == [0, 1]
    assert len(path.read_bytes().splitlines()) == 2
    restarted = JsonlStore(tmp_path / "runs")
    assert [event.seq for event in await restarted.load(sid)] == [0, 1]
    assert len(path.read_bytes().splitlines()) == 2


async def test_pending_append_retry_partial_failure_rolls_back_only_new_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-3/R5-4：重试时新增事件部分写入且回滚失败，恢复后只回滚新增段，保留旧事件。"""
    store, sid, path = _init(tmp_path)
    state = {"fail_fsync": True, "fail_truncate": True}
    _fail_fsync_and_truncate(monkeypatch, state)
    store.append(sid, _event(0))
    with pytest.raises(SessionError):
        await store.flush(sid, durable=True)

    store.append(sid, _event(1))
    state["fail_fsync"] = False
    original_open = Path.open
    partial_used = {"done": False}

    class _PartialWriter:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def __enter__(self) -> _PartialWriter:
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
            self._inner.close()  # type: ignore[attr-defined]
            return False

        def write(self, data: bytes) -> int:
            if not partial_used["done"]:
                partial_used["done"] = True
                self._inner.write(data[: max(1, len(data) // 2)])  # type: ignore[attr-defined]
                self._inner.flush()  # type: ignore[attr-defined]
                raise OSError("simulated retry partial write failure")
            return self._inner.write(data)  # type: ignore[attr-defined,no-any-return]

        def flush(self) -> None:
            self._inner.flush()  # type: ignore[attr-defined]

        def fileno(self) -> int:
            return self._inner.fileno()  # type: ignore[attr-defined,no-any-return]

    def patched_open(self: Path, mode: str = "r", *args: object, **kwargs: object) -> object:
        handle = original_open(self, mode, *args, **kwargs)
        if self == path and "a" in mode and not partial_used["done"]:
            return _PartialWriter(handle)
        return handle

    monkeypatch.setattr(Path, "open", patched_open)
    with pytest.raises(SessionError):
        await store.flush(sid, durable=True)
    # 回滚失败但旧 seq=0 仍在盘且完整出现一次；新增事件仍在缓冲区等待恢复。
    assert len(store._buffers[sid]) == 2
    disk_after_failure = path.read_bytes()
    first_line = disk_after_failure.split(b"\n", 1)[0]
    assert json.loads(first_line)["seq"] == 0
    assert len(disk_after_failure.split(b"\n", 1)[0]) > 0

    # 恢复文件系统：只回滚新增事件的不完整尾字节，再写入完整的新增事件。
    state["fail_truncate"] = False
    await store.flush(sid, durable=True)
    assert [event.seq for event in await store.load(sid)] == [0, 1]
    assert len(path.read_bytes().splitlines()) == 2
    restarted = JsonlStore(tmp_path / "runs")
    assert [event.seq for event in await restarted.load(sid)] == [0, 1]
