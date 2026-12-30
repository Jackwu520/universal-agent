"""P1-B worker 上报通道客户端：数据目录/端口发现、令牌头、HTTP 错误与 CLI 子命令。"""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from universal_agent.agenthub.orchestration_store import OrchestrationStore
from universal_agent.interfaces.cli import orchestration_report as report_client
from universal_agent.interfaces.cli.cli import app as cli_app


class _StubBackend:
    """记录最后一次上报请求的本机 HTTP 桩：可切换成功/错误响应。"""

    def __init__(self) -> None:
        self.response_status = 200
        self.response_body: dict[str, Any] = {
            "settled": True,
            "dispatch": {"id": "dsp_1", "status": "completed"},
            "task": {"id": "t1", "status": "ready"},
        }
        self.recorded: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    def __enter__(self) -> _StubBackend:
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("content-length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                stub.recorded.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": json.loads(raw),
                    }
                )
                payload = json.dumps(stub.response_body, ensure_ascii=False).encode("utf-8")
                self.send_response(stub.response_status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:
                return None

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


@pytest.fixture
def stub_backend() -> Iterator[_StubBackend]:
    with _StubBackend() as stub:
        yield stub


def _write_port(data_dir: Path, port: int | str) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "ui-port").write_text(str(port), encoding="utf-8")


def test_resolve_data_dir_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_dir = tmp_path / "from-env"
    explicit_dir = tmp_path / "from-arg"
    monkeypatch.setenv("UA_DATA_DIR", str(env_dir))

    assert report_client.resolve_data_dir(explicit_dir) == explicit_dir
    assert report_client.resolve_data_dir() == env_dir
    assert report_client.resolve_data_dir("   ") == env_dir

    monkeypatch.delenv("UA_DATA_DIR", raising=False)
    from universal_agent.config.settings import Settings

    fallback = tmp_path / "from-settings"

    class _FakeSettings:
        data_dir = fallback

    monkeypatch.setattr(Settings, "load", classmethod(lambda cls: _FakeSettings()))
    assert report_client.resolve_data_dir() == fallback


def test_post_orchestration_report_sends_token_and_payload(
    tmp_path: Path, stub_backend: _StubBackend
) -> None:
    data_dir = tmp_path / "data"
    _write_port(data_dir, stub_backend.port)
    store = OrchestrationStore(data_dir)
    try:
        token = store.report_token()
    finally:
        store.close()

    result = report_client.post_orchestration_report(
        dispatch_id=" dsp_1 ",
        outcome=" succeeded ",
        summary="改好了",
        files=[" a.py ", "", "b.py"],
        data_dir=data_dir,
        timeout_s=5.0,
    )
    assert result["settled"] is True and result["task"]["id"] == "t1"

    assert len(stub_backend.recorded) == 1
    request = stub_backend.recorded[0]
    assert request["path"] == "/internal/orchestration/dispatches/dsp_1/report"
    assert request["headers"]["x-ua-orch-token"] == token
    assert request["body"] == {
        "outcome": "succeeded",
        "summary": "改好了",
        "files": ["a.py", "b.py"],
    }


def test_post_orchestration_report_http_error_becomes_runtime_error(
    tmp_path: Path, stub_backend: _StubBackend
) -> None:
    data_dir = tmp_path / "data"
    _write_port(data_dir, stub_backend.port)
    stub_backend.response_status = 409
    stub_backend.response_body = {
        "detail": {"code": "DISPATCH_ALREADY_SETTLED", "message": "派发已结算"}
    }

    with pytest.raises(RuntimeError, match="HTTP 409"):
        report_client.post_orchestration_report(
            dispatch_id="dsp_1", outcome="failed", data_dir=data_dir, timeout_s=5.0
        )


def test_post_orchestration_report_backend_discovery_errors(tmp_path: Path) -> None:
    # 数据目录没有 ui-port → 找不到本机后端。
    with pytest.raises(RuntimeError, match="ui-port"):
        report_client.post_orchestration_report(
            dispatch_id="dsp_1", outcome="succeeded", data_dir=tmp_path / "missing"
        )

    # ui-port 非法（低端口/非数字）→ 端口无效。
    for bad in ("80", "abc"):
        bad_dir = tmp_path / f"bad-{bad}"
        _write_port(bad_dir, bad)
        with pytest.raises(RuntimeError, match=r"端口无效|ui-port"):
            report_client.post_orchestration_report(
                dispatch_id="dsp_1", outcome="succeeded", data_dir=bad_dir
            )

    # 端口合法但无人监听 → 无法连接。
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    closed_port = int(probe.getsockname()[1])
    probe.close()
    closed_dir = tmp_path / "closed"
    _write_port(closed_dir, closed_port)
    with pytest.raises(RuntimeError, match="无法连接"):
        report_client.post_orchestration_report(
            dispatch_id="dsp_1",
            outcome="succeeded",
            data_dir=closed_dir,
            timeout_s=2.0,
        )


def test_cli_orchestration_report_command(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    calls: list[dict[str, Any]] = []

    def fake_post(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"settled": True, "task": {"id": "t1", "status": "ready"}}

    monkeypatch.setattr(report_client, "post_orchestration_report", fake_post)

    ok = runner.invoke(
        cli_app,
        [
            "orchestration",
            "report",
            "--dispatch",
            "dsp_1",
            "--outcome",
            "succeeded",
            "--summary",
            "做完了",
            "--files",
            "a.py, b.py",
        ],
    )
    assert ok.exit_code == 0, ok.output
    assert "已上报：dispatch=dsp_1 task=t1 status=ready" in ok.output
    assert calls == [
        {
            "dispatch_id": "dsp_1",
            "outcome": "succeeded",
            "summary": "做完了",
            "files": ["a.py", "b.py"],
        }
    ]

    def failing_post(**kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("上报失败（HTTP 409）：已结算")

    monkeypatch.setattr(report_client, "post_orchestration_report", failing_post)
    failed = runner.invoke(
        cli_app,
        ["orchestration", "report", "--dispatch", "dsp_1", "--outcome", "failed"],
    )
    assert failed.exit_code == 1
    assert "上报失败（HTTP 409）" in failed.output
