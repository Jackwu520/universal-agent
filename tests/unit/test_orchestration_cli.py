"""P3-12 编排控制面 CLI：本机客户端（backend.json 发现、令牌头、路由载荷、错误映射）与子命令输出。"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from universal_agent.interfaces.cli.cli import app as cli_app
from universal_agent.interfaces.cli.orchestration_client import (
    OrchestrationClient,
    OrchestrationClientError,
)


class _StubBackend:
    """记录请求的本机 HTTP 桩：支持 GET/POST，响应体与状态码可切换。"""

    def __init__(self) -> None:
        self.response_status = 200
        self.response_body: dict[str, Any] = {}
        self.recorded: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    def _handle(self, method: str, handler: BaseHTTPRequestHandler) -> None:
        length = int(handler.headers.get("content-length", "0"))
        raw = handler.rfile.read(length).decode("utf-8") if length else ""
        self.recorded.append(
            {
                "method": method,
                "path": handler.path,
                "headers": {k.lower(): v for k, v in handler.headers.items()},
                "body": json.loads(raw) if raw else None,
            }
        )
        payload = json.dumps(self.response_body, ensure_ascii=False).encode("utf-8")
        handler.send_response(self.response_status)
        handler.send_header("content-type", "application/json")
        handler.send_header("content-length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)

    def __enter__(self) -> _StubBackend:
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                stub._handle("GET", self)

            def do_POST(self) -> None:
                stub._handle("POST", self)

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


def _write_backend(data_dir: Path, port: int, token: str = "tok-1") -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "backend.json").write_text(
        json.dumps({"port": port, "token": token, "pid": None}), encoding="utf-8"
    )


# —— 客户端：发现 / 令牌 / 路由载荷 ——


def test_client_requires_running_backend(tmp_path: Path) -> None:
    with pytest.raises(OrchestrationClientError, match=r"backend\.json"):
        OrchestrationClient(data_dir=tmp_path / "missing")


def test_client_methods_hit_routes_with_token_and_payload(
    tmp_path: Path, stub_backend: _StubBackend
) -> None:
    _write_backend(tmp_path, stub_backend.port, "tok-1")
    client = OrchestrationClient(data_dir=tmp_path)

    stub_backend.response_body = {"run": {"id": "run_1"}, "tasks": [], "gates": [], "messages": []}
    view = client.view("s/1")
    assert view["run"]["id"] == "run_1"
    request = stub_backend.recorded[-1]
    assert (request["method"], request["path"]) == ("GET", "/sessions/s%2F1/orchestration")
    assert request["headers"]["x-ua-control-token"] == "tok-1"
    assert request["body"] is None

    # 任务创建：只带非空可选字段；deps 始终是列表。
    client.create_task(
        "s1",
        spec="做调研",
        title="调研",
        task_id="t1",
        deps=["t0"],
        parent_id="p1",
        assignee="cli:codex",
    )
    request = stub_backend.recorded[-1]
    assert (request["method"], request["path"]) == ("POST", "/sessions/s1/orchestration/tasks")
    assert request["body"] == {
        "spec": "做调研",
        "deps": ["t0"],
        "title": "调研",
        "task_id": "t1",
        "parent_id": "p1",
        "assignee": "cli:codex",
    }
    client.create_task("s1", spec="最小")
    assert stub_backend.recorded[-1]["body"] == {"spec": "最小", "deps": []}

    client.dispatch_task("s1", "t1", participant="cli:codex")
    request = stub_backend.recorded[-1]
    assert (request["method"], request["path"]) == (
        "POST",
        "/sessions/s1/orchestration/tasks/t1/dispatch",
    )
    assert request["body"] == {"participant": "cli:codex"}
    client.dispatch_task("s1", "t1", participant="cli:codex", prompt="先读代码", timeout_s=5.0)
    assert stub_backend.recorded[-1]["body"] == {
        "participant": "cli:codex",
        "prompt": "先读代码",
    }

    client.task_output("s1", "t1")
    request = stub_backend.recorded[-1]
    assert (request["method"], request["path"]) == (
        "GET",
        "/sessions/s1/orchestration/tasks/t1/output",
    )

    client.create_gate("s1", "t1", question="继续？", options=["继续", "停止"])
    request = stub_backend.recorded[-1]
    assert (request["method"], request["path"]) == (
        "POST",
        "/sessions/s1/orchestration/tasks/t1/gate",
    )
    assert request["body"] == {"question": "继续？", "options": ["继续", "停止"]}
    client.create_gate("s1", "t1", question="继续？")
    assert stub_backend.recorded[-1]["body"] == {"question": "继续？", "options": []}

    client.resolve_gate("s1", "g1", resolution="继续")
    request = stub_backend.recorded[-1]
    assert (request["method"], request["path"]) == (
        "POST",
        "/sessions/s1/orchestration/gates/g1/resolve",
    )
    assert request["body"] == {"resolution": "继续"}

    client.send_message(
        "s1", subject="开工", body="先读代码", to="cli:codex", message_type="question"
    )
    request = stub_backend.recorded[-1]
    assert (request["method"], request["path"]) == (
        "POST",
        "/sessions/s1/orchestration/messages",
    )
    assert request["body"] == {
        "subject": "开工",
        "body": "先读代码",
        "to": "cli:codex",
        "type": "question",
        "sender": "user",
    }

    client.list_questions("s1", status="pending")
    request = stub_backend.recorded[-1]
    assert (request["method"], request["path"]) == (
        "GET",
        "/sessions/s1/orchestration/questions?status=pending",
    )
    client.list_questions("s1")
    assert stub_backend.recorded[-1]["path"] == "/sessions/s1/orchestration/questions"

    client.answer_question("s1", "q1", answer="方案A", answered_by="user")
    request = stub_backend.recorded[-1]
    assert (request["method"], request["path"]) == (
        "POST",
        "/sessions/s1/orchestration/questions/q1/answer",
    )
    assert request["body"] == {"answer": "方案A", "answered_by": "user"}
    client.answer_question("s1", "q1", answer="方案A")
    assert stub_backend.recorded[-1]["body"] == {"answer": "方案A"}


def test_client_http_and_connection_errors_become_client_error(
    tmp_path: Path, stub_backend: _StubBackend
) -> None:
    _write_backend(tmp_path, stub_backend.port)
    client = OrchestrationClient(data_dir=tmp_path)

    stub_backend.response_status = 409
    stub_backend.response_body = {"detail": {"code": "TASK_NOT_READY", "message": "任务还没就绪"}}
    with pytest.raises(OrchestrationClientError, match="HTTP 409") as conflict:
        client.dispatch_task("s1", "t1", participant="cli:codex")
    assert "TASK_NOT_READY：任务还没就绪" in str(conflict.value)

    stub_backend.response_status = 422
    stub_backend.response_body = {"detail": "请求体不合法"}
    with pytest.raises(OrchestrationClientError, match="HTTP 422") as invalid:
        client.send_message("s1", subject="x")
    assert "请求体不合法" in str(invalid.value)

    # 端口无人监听：连接失败也归为客户端错误。
    probe = OrchestrationClient(base_url="http://127.0.0.1:1", token="t", timeout_s=1.0)
    with pytest.raises(OrchestrationClientError, match="无法连接"):
        probe.view("s1")


# —— CLI：子命令输出与退出码 ——


def _invoke(monkeypatch: pytest.MonkeyPatch, data_dir: Path, *args: str) -> Any:
    monkeypatch.setenv("UA_DATA_DIR", str(data_dir))
    return CliRunner().invoke(cli_app, list(args))


def test_cli_status_text_and_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_backend: _StubBackend
) -> None:
    _write_backend(tmp_path, stub_backend.port)

    stub_backend.response_body = {"run": None, "tasks": [], "gates": [], "messages": []}
    empty = _invoke(monkeypatch, tmp_path, "orchestration", "status", "s1")
    assert empty.exit_code == 0, empty.output
    assert "该会话还没有编排运行" in empty.output

    stub_backend.response_body = {
        "run": {"id": "run_1", "status": "active", "objective": "目标"},
        "tasks": [
            {
                "id": "t1",
                "status": "ready",
                "assignee": "cli:codex",
                "title": "调研",
                "dispatches": [{"id": "d1"}],
            }
        ],
        "gates": [{"id": "g1", "task_id": "t1", "status": "pending", "question": "继续？"}],
        "messages": [{"id": "m1", "subject": "开工"}],
    }
    shown = _invoke(monkeypatch, tmp_path, "orchestration", "status", "s1")
    assert shown.exit_code == 0, shown.output
    assert "run run_1  status=active  目标" in shown.output
    assert "task t1  ready  assignee=cli:codex  dispatch=1  调研" in shown.output
    assert "gate g1  task=t1  pending  继续？" in shown.output
    assert "messages: 1（最近：开工）" in shown.output

    as_json = _invoke(monkeypatch, tmp_path, "orchestration", "status", "s1", "--json")
    assert as_json.exit_code == 0, as_json.output
    assert json.loads(as_json.output)["run"]["id"] == "run_1"


def test_cli_task_subcommands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_backend: _StubBackend
) -> None:
    _write_backend(tmp_path, stub_backend.port)

    stub_backend.response_body = {
        "task": {"id": "t1", "status": "ready"},
        "run": {"id": "run_1"},
    }
    created = _invoke(
        monkeypatch,
        tmp_path,
        "orchestration",
        "task",
        "create",
        "s1",
        "--spec",
        "做调研",
        "--title",
        "调研",
        "--task-id",
        "t1",
        "--deps",
        "t0, t9",
        "--assignee",
        "cli:codex",
    )
    assert created.exit_code == 0, created.output
    assert "已创建任务 t1（status=ready，run=run_1）" in created.output
    request = stub_backend.recorded[-1]
    assert request["path"] == "/sessions/s1/orchestration/tasks"
    assert request["body"] == {
        "spec": "做调研",
        "deps": ["t0", "t9"],
        "title": "调研",
        "task_id": "t1",
        "assignee": "cli:codex",
    }

    stub_backend.response_body = {"task": {"id": "t1", "status": "completed"}}
    dispatched = _invoke(
        monkeypatch,
        tmp_path,
        "orchestration",
        "task",
        "dispatch",
        "s1",
        "t1",
        "--participant",
        "cli:codex",
        "--prompt",
        "先去读代码",
    )
    assert dispatched.exit_code == 0, dispatched.output
    assert "已派发任务 t1（status=completed）" in dispatched.output
    request = stub_backend.recorded[-1]
    assert request["path"] == "/sessions/s1/orchestration/tasks/t1/dispatch"
    assert request["body"] == {"participant": "cli:codex", "prompt": "先去读代码"}

    stub_backend.response_body = {"dispatches": []}
    no_output = _invoke(monkeypatch, tmp_path, "orchestration", "task", "output", "s1", "t1")
    assert no_output.exit_code == 0, no_output.output
    assert "还没有派发记录" in no_output.output

    stub_backend.response_body = {
        "dispatches": [
            {
                "id": "d1",
                "attempt": 1,
                "status": "completed",
                "participant": "cli:codex",
                "output_available": True,
                "output": "改好了",
            },
            {
                "id": "d2",
                "attempt": 2,
                "status": "failed",
                "participant": "cli:codex",
                "output_available": False,
                "output": None,
            },
        ]
    }
    shown = _invoke(monkeypatch, tmp_path, "orchestration", "task", "output", "s1", "t1")
    assert shown.exit_code == 0, shown.output
    assert "dispatch d1  attempt=1  status=completed  participant=cli:codex" in shown.output
    assert "改好了" in shown.output
    assert "（无输出子会话记录）" in shown.output


def test_cli_gate_and_message_subcommands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_backend: _StubBackend
) -> None:
    _write_backend(tmp_path, stub_backend.port)

    stub_backend.response_body = {
        "gate": {"id": "g1"},
        "task": {"id": "t1", "status": "blocked"},
    }
    gate = _invoke(
        monkeypatch,
        tmp_path,
        "orchestration",
        "gate",
        "create",
        "s1",
        "t1",
        "--question",
        "继续？",
        "--options",
        "继续, 停止",
    )
    assert gate.exit_code == 0, gate.output
    assert "已创建门禁 g1（任务 t1 status=blocked）" in gate.output
    request = stub_backend.recorded[-1]
    assert request["path"] == "/sessions/s1/orchestration/tasks/t1/gate"
    assert request["body"] == {"question": "继续？", "options": ["继续", "停止"]}

    stub_backend.response_body = {
        "gate": {"id": "g1", "resolution": "继续"},
        "task": {"id": "t1", "status": "ready"},
    }
    resolved = _invoke(
        monkeypatch,
        tmp_path,
        "orchestration",
        "gate",
        "resolve",
        "s1",
        "g1",
        "--resolution",
        "继续",
    )
    assert resolved.exit_code == 0, resolved.output
    assert "已决议门禁 g1（resolution=继续，任务 t1 status=ready）" in resolved.output
    assert stub_backend.recorded[-1]["body"] == {"resolution": "继续"}

    stub_backend.response_body = {
        "message": {"id": "msg_1", "type": "question", "to": "run:run_1"},
        "orchestration": {"run": None, "tasks": [], "gates": [], "messages": []},
    }
    sent = _invoke(
        monkeypatch,
        tmp_path,
        "orchestration",
        "message",
        "send",
        "s1",
        "--subject",
        "开工",
        "--body",
        "先读代码",
        "--type",
        "question",
    )
    assert sent.exit_code == 0, sent.output
    assert "已记录消息 msg_1（type=question，to=run:run_1）" in sent.output
    request = stub_backend.recorded[-1]
    assert request["path"] == "/sessions/s1/orchestration/messages"
    assert request["body"] == {
        "subject": "开工",
        "body": "先读代码",
        "to": "",
        "type": "question",
        "sender": "user",
    }


def test_cli_errors_exit_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_backend: _StubBackend
) -> None:
    _write_backend(tmp_path, stub_backend.port)
    stub_backend.response_status = 409
    stub_backend.response_body = {"detail": {"code": "TASK_NOT_READY", "message": "任务还没就绪"}}
    failed = _invoke(
        monkeypatch,
        tmp_path,
        "orchestration",
        "task",
        "dispatch",
        "s1",
        "t1",
        "--participant",
        "cli:codex",
    )
    assert failed.exit_code == 1
    assert "HTTP 409" in failed.output

    missing = _invoke(monkeypatch, tmp_path / "no-backend", "orchestration", "status", "s1")
    assert missing.exit_code == 1
    assert "backend.json" in missing.output


def test_cli_questions_and_answer_subcommands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_backend: _StubBackend
) -> None:
    _write_backend(tmp_path, stub_backend.port)

    stub_backend.response_body = {"run": {"id": "run_1"}, "questions": []}
    empty = _invoke(monkeypatch, tmp_path, "orchestration", "questions", "s1")
    assert empty.exit_code == 0, empty.output
    assert "当前没有 worker 提问" in empty.output

    stub_backend.response_body = {
        "run": {"id": "run_1"},
        "questions": [
            {
                "id": "q1",
                "status": "pending",
                "dispatch_id": "dsp_1",
                "question": "选哪个方案？",
                "answer": None,
            },
            {
                "id": "q0",
                "status": "answered",
                "dispatch_id": "dsp_0",
                "question": "跑全量吗？",
                "answer": "跑",
            },
        ],
    }
    listed = _invoke(
        monkeypatch, tmp_path, "orchestration", "questions", "s1", "--status", "pending"
    )
    assert listed.exit_code == 0, listed.output
    assert "q1  pending  dispatch=dsp_1  选哪个方案？" in listed.output
    assert (
        stub_backend.recorded[-1]["path"] == "/sessions/s1/orchestration/questions?status=pending"
    )
    all_listed = _invoke(monkeypatch, tmp_path, "orchestration", "questions", "s1")
    assert "答复：跑" in all_listed.output

    # status 命令顺带展示待答提问。
    stub_backend.response_body = {
        "run": {"id": "run_1", "status": "active", "objective": "目标"},
        "tasks": [],
        "gates": [],
        "questions": [
            {"id": "q1", "status": "pending", "dispatch_id": "dsp_1", "question": "选哪个方案？"}
        ],
        "messages": [],
    }
    with_question = _invoke(monkeypatch, tmp_path, "orchestration", "status", "s1")
    assert "question q1  dispatch=dsp_1  选哪个方案？" in with_question.output

    stub_backend.response_body = {
        "question": {"id": "q1", "status": "answered"},
        "dispatch": {"id": "dsp_1", "status": "waiting"},
        "task": {"id": "t1", "status": "dispatched"},
    }
    answered = _invoke(
        monkeypatch,
        tmp_path,
        "orchestration",
        "answer",
        "s1",
        "q1",
        "--answer",
        "方案A",
        "--by",
        "user",
    )
    assert answered.exit_code == 0, answered.output
    assert "已回答提问 q1（dispatch dsp_1 status=waiting）" in answered.output
    request = stub_backend.recorded[-1]
    assert request["path"] == "/sessions/s1/orchestration/questions/q1/answer"
    assert request["body"] == {"answer": "方案A", "answered_by": "user"}


def test_client_inbox_ack_and_reply_to(tmp_path: Path, stub_backend: _StubBackend) -> None:
    _write_backend(tmp_path, stub_backend.port, "tok-1")
    client = OrchestrationClient(data_dir=tmp_path)

    stub_backend.response_body = {"run": {"id": "run_1"}, "reader": "user", "messages": []}
    client.inbox("s1", reader="dispatch:dsp_1", peek=True, limit=5)
    request = stub_backend.recorded[-1]
    assert request["method"] == "GET"
    assert request["path"] == (
        "/sessions/s1/orchestration/inbox?reader=dispatch%3Adsp_1&peek=true&limit=5"
    )
    assert request["headers"]["x-ua-control-token"] == "tok-1"

    client.inbox("s1")
    assert stub_backend.recorded[-1]["path"] == (
        "/sessions/s1/orchestration/inbox?reader=user&peek=false&limit=100"
    )

    stub_backend.response_body = {"message": {"id": "msg_1", "read": True}, "reader": "user"}
    client.ack_message("s1", "msg_1", reader="cli:codex")
    request = stub_backend.recorded[-1]
    assert (request["method"], request["path"]) == (
        "POST",
        "/sessions/s1/orchestration/messages/msg_1/ack",
    )
    assert request["body"] == {"reader": "cli:codex", "ack": True}

    client.send_message("s1", subject="答复", body="方案A", reply_to="msg_0")
    request = stub_backend.recorded[-1]
    assert request["body"]["reply_to"] == "msg_0"


def test_cli_check_send_ack_and_delivery_hints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_backend: _StubBackend
) -> None:
    _write_backend(tmp_path, stub_backend.port)

    # 无参数：提示用法并非零退出。
    missing = _invoke(monkeypatch, tmp_path, "orchestration", "check")
    assert missing.exit_code == 1
    assert "--dispatch" in missing.output

    stub_backend.response_body = {"run": {"id": "run_1"}, "reader": "user", "messages": []}
    empty = _invoke(monkeypatch, tmp_path, "orchestration", "check", "s1")
    assert empty.exit_code == 0, empty.output
    assert "没有新消息" in empty.output
    assert stub_backend.recorded[-1]["path"] == (
        "/sessions/s1/orchestration/inbox?reader=user&peek=false&limit=100"
    )

    stub_backend.response_body = {
        "run": {"id": "run_1"},
        "reader": "user",
        "messages": [
            {
                "id": "msg_1",
                "type": "question",
                "from": "cli:a",
                "to": "user",
                "subject": "用哪个方案？",
                "body": "选 A 还是 B",
                "reply_to": None,
            },
            {
                "id": "msg_2",
                "type": "status",
                "from": "cli:b",
                "to": "user",
                "subject": "进展",
                "body": "",
                "reply_to": "msg_1",
            },
        ],
    }
    listed = _invoke(monkeypatch, tmp_path, "orchestration", "check", "s1")
    assert listed.exit_code == 0, listed.output
    assert "[question] msg_1  cli:a → user  用哪个方案？" in listed.output
    assert "  选 A 还是 B" in listed.output
    assert "reply_to=msg_1" in listed.output

    # --ack：逐条确认收到（使用服务端返回的规范 reader）。
    acked = _invoke(monkeypatch, tmp_path, "orchestration", "check", "s1", "--ack")
    assert acked.exit_code == 0, acked.output
    assert "已确认 2 条消息" in acked.output
    ack_requests = [item for item in stub_backend.recorded if item["path"].endswith("/ack")]
    assert [item["path"] for item in ack_requests] == [
        "/sessions/s1/orchestration/messages/msg_1/ack",
        "/sessions/s1/orchestration/messages/msg_2/ack",
    ]
    assert ack_requests[0]["body"] == {"reader": "user", "ack": True}

    # message send --reply-to + 自动答复/等待提示。
    stub_backend.response_body = {
        "message": {"id": "msg_9", "type": "status", "to": "cli:a"},
        "auto_answered": "q1",
        "deliveries": [
            {
                "dispatch_id": "dsp_1",
                "dispatch_status": "waiting",
                "pending_question": None,
                "wake_requested": True,
            }
        ],
    }
    replied = _invoke(
        monkeypatch,
        tmp_path,
        "orchestration",
        "message",
        "send",
        "s1",
        "--subject",
        "答复",
        "--body",
        "方案A",
        "--to",
        "dispatch:dsp_1",
        "--reply-to",
        "msg_1",
    )
    assert replied.exit_code == 0, replied.output
    assert "已记录消息 msg_9" in replied.output
    assert "已作为提问 q1 的答复" in replied.output
    assert "已安排唤醒" in replied.output
    request = stub_backend.recorded[-1]
    assert request["body"]["reply_to"] == "msg_1"
    assert request["body"]["to"] == "dispatch:dsp_1"

    stub_backend.response_body = {
        "message": {"id": "msg_10", "type": "status", "to": "dispatch:dsp_1"},
        "deliveries": [
            {
                "dispatch_id": "dsp_1",
                "dispatch_status": "waiting",
                "pending_question": "q2",
                "wake_requested": False,
            }
        ],
    }
    queued = _invoke(
        monkeypatch,
        tmp_path,
        "orchestration",
        "message",
        "send",
        "s1",
        "--subject",
        "补充",
        "--to",
        "dispatch:dsp_1",
    )
    assert queued.exit_code == 0, queued.output
    assert "正等待提问 q2" in queued.output
    assert "随答复一并投递" in queued.output

    # message ack 子命令。
    stub_backend.response_body = {
        "message": {"id": "msg_1", "read": True},
        "reader": "cli:a",
        "receipts": [],
    }
    acked_one = _invoke(
        monkeypatch,
        tmp_path,
        "orchestration",
        "message",
        "ack",
        "s1",
        "msg_1",
        "--reader",
        "cli:a",
    )
    assert acked_one.exit_code == 0, acked_one.output
    assert "已确认消息 msg_1（reader=cli:a）" in acked_one.output
    request = stub_backend.recorded[-1]
    assert request["path"] == "/sessions/s1/orchestration/messages/msg_1/ack"
    assert request["body"] == {"reader": "cli:a", "ack": True}
