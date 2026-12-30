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

from universal_agent.interfaces.cli import orchestration_report as report_client
from universal_agent.interfaces.cli.cli import app as cli_app
from universal_agent.orchestration.store import OrchestrationStore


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
            def _record_and_respond(self, method: str) -> None:
                length = int(self.headers.get("content-length", "0"))
                raw = self.rfile.read(length).decode("utf-8") if length else ""
                stub.recorded.append(
                    {
                        "method": method,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": json.loads(raw) if raw else None,
                    }
                )
                payload = json.dumps(stub.response_body, ensure_ascii=False).encode("utf-8")
                self.send_response(stub.response_status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self) -> None:
                self._record_and_respond("POST")

            def do_GET(self) -> None:
                self._record_and_respond("GET")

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


def test_ask_question_and_poll_answer_via_channel(
    tmp_path: Path, stub_backend: _StubBackend
) -> None:
    data_dir = tmp_path / "data"
    _write_port(data_dir, stub_backend.port)
    store = OrchestrationStore(data_dir)
    try:
        token = store.report_token()
    finally:
        store.close()

    stub_backend.response_body = {"question": {"id": "q_1", "status": "pending"}}
    created = report_client.ask_orchestration_question(
        dispatch_id=" dsp_1 ",
        question=" 用哪个方案？ ",
        options=["方案A", " ", "方案B"],
        data_dir=data_dir,
        timeout_s=5.0,
    )
    assert created["question"]["id"] == "q_1"
    request = stub_backend.recorded[-1]
    assert request["method"] == "POST"
    assert request["path"] == "/internal/orchestration/dispatches/dsp_1/ask"
    assert request["headers"]["x-ua-orch-token"] == token
    assert request["body"] == {"question": "用哪个方案？", "options": ["方案A", "方案B"]}

    # 轮询：已答复时立即返回提问记录。
    stub_backend.response_body = {
        "question": {"id": "q_1", "status": "answered", "answer": "方案A", "answered_by": "user"}
    }
    fetched = report_client.fetch_orchestration_question(" q_1 ", data_dir=data_dir)
    assert fetched["question"]["status"] == "answered"
    request = stub_backend.recorded[-1]
    assert request["method"] == "GET"
    assert request["path"] == "/internal/orchestration/questions/q_1"
    assert request["headers"]["x-ua-orch-token"] == token

    waited = report_client.wait_for_orchestration_answer(
        "q_1", data_dir=data_dir, poll_s=0.05, timeout_s=1.0
    )
    assert waited["answer"] == "方案A"

    # 作废提问也立即返回，不无限轮询。
    stub_backend.response_body = {"question": {"id": "q_1", "status": "expired"}}
    expired = report_client.wait_for_orchestration_answer(
        "q_1", data_dir=data_dir, poll_s=0.05, timeout_s=1.0
    )
    assert expired["status"] == "expired"

    # 一直 pending：超时抛 RuntimeError。
    stub_backend.response_body = {"question": {"id": "q_1", "status": "pending"}}
    with pytest.raises(RuntimeError, match="等待答复超时"):
        report_client.wait_for_orchestration_answer(
            "q_1", data_dir=data_dir, poll_s=0.05, timeout_s=0.2
        )


def test_cli_orchestration_ask_command(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    ask_calls: list[dict[str, Any]] = []
    wait_calls: list[dict[str, Any]] = []
    outcome: dict[str, Any] = {"status": "answered", "answer": "方案A"}

    def fake_ask(**kwargs: Any) -> dict[str, Any]:
        ask_calls.append(kwargs)
        return {"question": {"id": "q_1", "status": "pending"}}

    def fake_wait(question_id: str, **kwargs: Any) -> dict[str, Any]:
        wait_calls.append({"question_id": question_id, **kwargs})
        return dict(outcome)

    monkeypatch.setattr(report_client, "ask_orchestration_question", fake_ask)
    monkeypatch.setattr(report_client, "wait_for_orchestration_answer", fake_wait)

    answered = runner.invoke(
        cli_app,
        [
            "orchestration",
            "ask",
            "--dispatch",
            "dsp_1",
            "--question",
            "用哪个方案？",
            "--options",
            "方案A, 方案B",
            "--timeout",
            "12",
        ],
    )
    assert answered.exit_code == 0, answered.output
    assert "答复：方案A" in answered.output
    assert ask_calls == [
        {"dispatch_id": "dsp_1", "question": "用哪个方案？", "options": ["方案A", "方案B"]}
    ]
    assert wait_calls == [{"question_id": "q_1", "timeout_s": 12.0}]

    # --no-wait：只登记不等待。
    ask_calls.clear()
    wait_calls.clear()
    no_wait = runner.invoke(
        cli_app,
        ["orchestration", "ask", "--dispatch", "dsp_1", "--question", "x", "--no-wait"],
    )
    assert no_wait.exit_code == 0, no_wait.output
    assert "已提问：question=q_1 dispatch=dsp_1（未等待答复）" in no_wait.output
    assert wait_calls == []

    # 提问随派发作废 → 退出码 2。
    outcome = {"status": "expired"}
    expired = runner.invoke(
        cli_app, ["orchestration", "ask", "--dispatch", "dsp_1", "--question", "x"]
    )
    assert expired.exit_code == 2
    assert "提问未获答复" in expired.output

    # 通道错误 → 退出码 1。
    def failing_ask(**kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("提问失败（HTTP 409）：派发已结算")

    monkeypatch.setattr(report_client, "ask_orchestration_question", failing_ask)
    failed = runner.invoke(
        cli_app, ["orchestration", "ask", "--dispatch", "dsp_1", "--question", "x"]
    )
    assert failed.exit_code == 1
    assert "提问失败（HTTP 409）" in failed.output


def test_check_inbox_ack_and_send_via_channel(tmp_path: Path, stub_backend: _StubBackend) -> None:
    data_dir = tmp_path / "data"
    _write_port(data_dir, stub_backend.port)
    store = OrchestrationStore(data_dir)
    try:
        token = store.report_token()
    finally:
        store.close()

    stub_backend.response_body = {
        "messages": [
            {"id": "msg_1", "type": "status", "subject": "改一下", "body": "先别提交"},
            {"id": "msg_2", "type": "status", "subject": "补充", "body": ""},
        ]
    }
    peeked = report_client.check_orchestration_inbox(
        " dsp_1 ", peek=True, limit=5, data_dir=data_dir, timeout_s=5.0
    )
    assert [m["id"] for m in peeked["messages"]] == ["msg_1", "msg_2"] and peeked["acked"] == 0
    request = stub_backend.recorded[-1]
    assert request["method"] == "GET"
    assert request["path"] == "/internal/orchestration/dispatches/dsp_1/inbox?peek=true&limit=5"
    assert request["headers"]["x-ua-orch-token"] == token
    assert request["body"] is None

    # --ack：读取后逐条确认收到。
    report_client.check_orchestration_inbox("dsp_1", ack=True, data_dir=data_dir, timeout_s=5.0)
    paths = [item["method"] + " " + item["path"] for item in stub_backend.recorded[-3:]]
    assert paths == [
        "GET /internal/orchestration/dispatches/dsp_1/inbox?peek=false&limit=100",
        "POST /internal/orchestration/messages/msg_1/ack",
        "POST /internal/orchestration/messages/msg_2/ack",
    ]
    assert stub_backend.recorded[-1]["body"] == {"dispatch_id": "dsp_1"}
    assert stub_backend.recorded[-1]["headers"]["x-ua-orch-token"] == token

    report_client.ack_orchestration_message(" msg_2 ", dispatch_id="dsp_1", data_dir=data_dir)
    assert stub_backend.recorded[-1]["path"] == "/internal/orchestration/messages/msg_2/ack"

    stub_backend.response_body = {"message": {"id": "msg_3", "type": "status", "to": "@all"}}
    sent = report_client.send_orchestration_message(
        dispatch_id=" dsp_1 ",
        subject=" 进展 ",
        body="改了一半",
        message_type="escalation",
        to="@all",
        reply_to="msg_1",
        data_dir=data_dir,
        timeout_s=5.0,
    )
    assert sent["message"]["id"] == "msg_3"
    request = stub_backend.recorded[-1]
    assert request["method"] == "POST"
    assert request["path"] == "/internal/orchestration/dispatches/dsp_1/messages"
    assert request["headers"]["x-ua-orch-token"] == token
    assert request["body"] == {
        "subject": "进展",
        "body": "改了一半",
        "type": "escalation",
        "to": "@all",
        "reply_to": "msg_1",
    }


def test_cli_orchestration_check_and_send_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    check_calls: list[dict[str, Any]] = []
    send_calls: list[dict[str, Any]] = []
    inbox: dict[str, Any] = {
        "messages": [
            {
                "id": "msg_1",
                "type": "status",
                "from": "user",
                "to": "dispatch:dsp_1",
                "subject": "改一下",
                "body": "先别提交",
                "reply_to": "msg_0",
            }
        ],
        "acked": 1,
    }

    def fake_check(dispatch_id: str, **kwargs: Any) -> dict[str, Any]:
        check_calls.append({"dispatch_id": dispatch_id, **kwargs})
        return dict(inbox)

    def fake_send(**kwargs: Any) -> dict[str, Any]:
        send_calls.append(kwargs)
        return {"message": {"id": "msg_2", "type": "status", "to": "@all"}}

    monkeypatch.setattr(report_client, "check_orchestration_inbox", fake_check)
    monkeypatch.setattr(report_client, "send_orchestration_message", fake_send)

    checked = runner.invoke(
        cli_app,
        [
            "orchestration",
            "check",
            "--dispatch",
            "dsp_1",
            "--ack",
            "--peek",
            "--limit",
            "5",
        ],
    )
    assert checked.exit_code == 0, checked.output
    assert "[status] msg_1  user → dispatch:dsp_1  改一下  reply_to=msg_0" in checked.output
    assert "  先别提交" in checked.output
    assert "已确认 1 条消息" in checked.output
    assert check_calls == [{"dispatch_id": "dsp_1", "peek": True, "ack": True, "limit": 5}]

    inbox = {"messages": [], "acked": 0}
    empty = runner.invoke(cli_app, ["orchestration", "check", "--dispatch", "dsp_1"])
    assert empty.exit_code == 0, empty.output
    assert "没有新消息" in empty.output

    both = runner.invoke(cli_app, ["orchestration", "check", "s1", "--dispatch", "dsp_1"])
    assert both.exit_code == 1 and "--dispatch 与 session_id 只能给一个" in both.output

    sent = runner.invoke(
        cli_app,
        [
            "orchestration",
            "send",
            "--dispatch",
            "dsp_1",
            "--subject",
            "进展",
            "--body",
            "改了一半",
            "--type",
            "escalation",
            "--to",
            "@all",
            "--reply-to",
            "msg_1",
        ],
    )
    assert sent.exit_code == 0, sent.output
    assert "已发送消息 msg_2（type=status，to=@all）" in sent.output
    assert send_calls == [
        {
            "dispatch_id": "dsp_1",
            "subject": "进展",
            "body": "改了一半",
            "message_type": "escalation",
            "to": "@all",
            "reply_to": "msg_1",
        }
    ]

    def failing_check(dispatch_id: str, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("读取消息失败（HTTP 404）：未知派发")

    monkeypatch.setattr(report_client, "check_orchestration_inbox", failing_check)
    failed = runner.invoke(cli_app, ["orchestration", "check", "--dispatch", "dsp_1"])
    assert failed.exit_code == 1 and "读取消息失败（HTTP 404）" in failed.output

    def failing_send(**kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("发送消息失败（HTTP 409）：派发已结算")

    monkeypatch.setattr(report_client, "send_orchestration_message", failing_send)
    failed_send = runner.invoke(
        cli_app, ["orchestration", "send", "--dispatch", "dsp_1", "--subject", "x"]
    )
    assert failed_send.exit_code == 1 and "发送消息失败（HTTP 409）" in failed_send.output
