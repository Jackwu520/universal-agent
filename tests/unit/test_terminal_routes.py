"""网页内嵌终端路由（WebSocket）契约测试。

用桩会话替代真实 PTY：覆盖未授权拒绝（4403）、回环校验、cwd 固定为工作区、
ready → binary 输出、input/resize 帧、坏帧 BAD_INPUT、shell 退出发 exit 帧、
断开即终止子进程与并发会话上限。真实 PTY 桥接只在对应的平台分支里运行。
"""

from __future__ import annotations

import queue
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from universal_agent.interfaces.api import routes_terminal
from universal_agent.interfaces.api.product_support import ApiDeps
from universal_agent.interfaces.api.routes_terminal import (
    MAX_INPUT_CHARS,
    WS_BAD_AUTH_CODE,
    active_terminal_sessions,
    register_terminal_routes,
)

ADMIN_TOKEN = "terminal-test-admin-token"
LOOPBACK = ("127.0.0.1", 50000)
REMOTE = ("203.0.113.9", 50000)


class _FakeSession:
    """可脚本化的 PTY 桩：read 阻塞等队列，write/resize 回显一条输出便于断言。"""

    def __init__(self, cwd: Path, cols: int, rows: int, env: dict[str, str]) -> None:
        self.shell = "fake-shell"
        self.cwd = cwd
        self.cols = cols
        self.rows = rows
        self.env = env
        self.queue: queue.Queue[bytes | None] = queue.Queue()
        self.writes: list[str] = []
        self.resizes: list[tuple[int, int]] = []
        self.closed = threading.Event()

    def read(self) -> bytes:
        item = self.queue.get()
        if item is None:
            return b""
        return item

    def write(self, data: str) -> None:
        self.writes.append(data)
        self.queue.put(f"echo:{data}".encode())

    def resize(self, cols: int, rows: int) -> None:
        self.resizes.append((cols, rows))
        self.queue.put(f"resize:{cols}x{rows}".encode())

    def close(self) -> None:
        self.closed.set()
        self.queue.put(None)


class _Factory:
    def __init__(self) -> None:
        self.sessions: list[_FakeSession] = []

    def __call__(self, cwd: Path, cols: int, rows: int, env: dict[str, str]) -> _FakeSession:
        session = _FakeSession(cwd, cols, rows, env)
        self.sessions.append(session)
        return session


def _build_app(factory: Any, root: Path | None) -> FastAPI:
    runtime = SimpleNamespace(execution=SimpleNamespace(workspace=SimpleNamespace(root=root)))
    state = SimpleNamespace(admin_token=ADMIN_TOKEN)
    deps = ApiDeps(state=state, get_runtime=lambda: runtime, resident=None, open_session=None)
    app = FastAPI()
    register_terminal_routes(app, deps, [], open_session=factory)
    return app


def _wait_for(predicate: Any, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def test_terminal_rejects_missing_wrong_credentials_and_non_loopback(tmp_path: Path) -> None:
    factory = _Factory()
    app = _build_app(factory, tmp_path)
    with TestClient(app, client=LOOPBACK) as client:
        for url, headers in (
            ("/terminal/stream", {}),
            ("/terminal/stream?token=wrong-token", {}),
            ("/terminal/stream", {"x-ua-control-token": "wrong-token"}),
        ):
            with pytest.raises(WebSocketDisconnect) as exc:
                with client.websocket_connect(url, headers=headers):
                    pass
            assert exc.value.code == WS_BAD_AUTH_CODE
    # 非回环来源：即使带对了管理凭据也拒绝（终端只给本机用）。
    with TestClient(app, client=REMOTE) as remote:
        with pytest.raises(WebSocketDisconnect) as exc:
            with remote.websocket_connect(f"/terminal/stream?token={ADMIN_TOKEN}"):
                pass
        assert exc.value.code == WS_BAD_AUTH_CODE
    assert factory.sessions == []
    assert active_terminal_sessions() == 0


def test_terminal_stream_ready_input_resize_and_close(tmp_path: Path) -> None:
    factory = _Factory()
    app = _build_app(factory, tmp_path)
    with TestClient(app, client=LOOPBACK) as client:
        with client.websocket_connect(
            f"/terminal/stream?token={ADMIN_TOKEN}&cols=120&rows=30"
        ) as ws:
            ready = ws.receive_json()
            assert ready == {
                "type": "ready",
                "shell": "fake-shell",
                "cwd": str(tmp_path.resolve()),
                "cols": 120,
                "rows": 30,
            }
            session = factory.sessions[0]
            assert session.cwd == tmp_path.resolve()
            assert session.env["TERM"] == "xterm-256color"

            ws.send_json({"type": "input", "data": "ls\r"})
            assert ws.receive_bytes() == b"echo:ls\r"
            assert session.writes == ["ls\r"]

            ws.send_json({"type": "resize", "cols": 200, "rows": 50})
            assert ws.receive_bytes() == b"resize:200x50"
            assert session.resizes == [(200, 50)]

            # 越界尺寸夹到合法范围，不接受任意值。
            ws.send_json({"type": "resize", "cols": 9999, "rows": 1})
            assert ws.receive_bytes() == b"resize:400x5"

        assert session.closed.wait(3.0) is True
    assert _wait_for(lambda: active_terminal_sessions() == 0) is True


def test_terminal_rejects_bad_frames_without_writing_to_pty(tmp_path: Path) -> None:
    factory = _Factory()
    app = _build_app(factory, tmp_path)
    with TestClient(app, client=LOOPBACK) as client:
        with client.websocket_connect(f"/terminal/stream?token={ADMIN_TOKEN}") as ws:
            assert ws.receive_json()["type"] == "ready"
            session = factory.sessions[0]

            ws.send_text("not-json")
            assert ws.receive_json()["code"] == "BAD_INPUT"
            ws.send_json({"type": "nope"})
            assert ws.receive_json()["code"] == "BAD_INPUT"
            ws.send_json({"type": "input", "data": 123})
            assert ws.receive_json()["code"] == "BAD_INPUT"
            ws.send_json({"type": "input", "data": "x" * (MAX_INPUT_CHARS + 1)})
            assert ws.receive_json()["code"] == "BAD_INPUT"
            ws.send_bytes(b"raw-bytes")
            assert ws.receive_json()["code"] == "BAD_INPUT"
            assert session.writes == []
        assert session.closed.wait(3.0) is True


def test_terminal_shell_exit_sends_exit_frame_and_releases_slot(tmp_path: Path) -> None:
    factory = _Factory()
    app = _build_app(factory, tmp_path)
    with TestClient(app, client=LOOPBACK) as client:
        with client.websocket_connect(f"/terminal/stream?token={ADMIN_TOKEN}") as ws:
            assert ws.receive_json()["type"] == "ready"
            session = factory.sessions[0]
            session.queue.put(b"bye\r\n")
            assert ws.receive_bytes() == b"bye\r\n"
            session.queue.put(None)
            assert ws.receive_json() == {"type": "exit"}
        assert session.closed.wait(3.0) is True
    assert _wait_for(lambda: active_terminal_sessions() == 0) is True


def test_terminal_rejects_unavailable_workspace(tmp_path: Path) -> None:
    factory = _Factory()
    app = _build_app(factory, None)
    with TestClient(app, client=LOOPBACK) as client:
        with client.websocket_connect(f"/terminal/stream?token={ADMIN_TOKEN}") as ws:
            frame = ws.receive_json()
            assert frame["type"] == "error"
            assert frame["code"] == "UNAVAILABLE"
    assert factory.sessions == []
    assert active_terminal_sessions() == 0


def test_terminal_limits_concurrent_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(routes_terminal, "MAX_ACTIVE_SESSIONS", 1)
    factory = _Factory()
    app = _build_app(factory, tmp_path)
    with TestClient(app, client=LOOPBACK) as client:
        with client.websocket_connect(f"/terminal/stream?token={ADMIN_TOKEN}") as first:
            assert first.receive_json()["type"] == "ready"
            with client.websocket_connect(f"/terminal/stream?token={ADMIN_TOKEN}") as second:
                frame = second.receive_json()
                assert frame["type"] == "error"
                assert frame["code"] == "TOO_MANY_SESSIONS"
        assert _wait_for(lambda: active_terminal_sessions() == 0) is True
        # 槽位释放后可以重新打开。
        with client.websocket_connect(f"/terminal/stream?token={ADMIN_TOKEN}") as third:
            assert third.receive_json()["type"] == "ready"
    assert len(factory.sessions) == 2
    assert _wait_for(lambda: active_terminal_sessions() == 0) is True
