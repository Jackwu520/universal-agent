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
