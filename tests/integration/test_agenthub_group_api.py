"""多智能体群聊（Agent Hub M2/M3）接口冒烟。

覆盖：建群校验与默认值、@点名/主持/并行路由、轮次预算耗尽、全体暂停与恢复、
统一审批卡聚合、SSE/非流式派发，以及写任务 claim → worktree 写 → submit →
merge（经变更台账可撤销）/ reject 与跨工作区归属校验。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelCapability, ModelSelection
from universal_agent.orchestration import WorkerReport
from universal_agent.orchestration.store import OrchestrationStore
from universal_agent.security.permission import ApprovalRequest, DangerLevel, PermissionMode

_FAKE_CLI = r"""
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]


def read_prompt():
    if "-p" in args:
        idx = args.index("-p")
        if idx + 1 < len(args) and not args[idx + 1].startswith("-"):
            return args[idx + 1]
    data = sys.stdin.read()
    return data if data else ""


prompt = read_prompt()
# 完成协议：只看【本次请求】段（群聊历史里可能带着上一轮的标记）。
request_text = prompt.rsplit("【本次请求】", 1)[-1] if "【本次请求】" in prompt else prompt
if "HANG" in request_text:
    # 看护测试：不出任何事件，模拟卡死的进程（被看护取消后尽快结束）。
    for _ in range(400):
        time.sleep(0.05)
if "SLOW" in request_text:
    # 心跳测试：首事件晚于心跳节流窗口，验证事件推进 last_heartbeat_at。
    time.sleep(1.3)
barrier_dir = os.environ.get("UA_FAKE_BARRIER_DIR")
barrier_seen = None
if barrier_dir and "barrier" in prompt:
    os.makedirs(barrier_dir, exist_ok=True)
    with open(os.path.join(barrier_dir, "claude.started"), "w", encoding="utf-8") as fh:
        fh.write("1")
    barrier_seen = False
    peer = os.path.join(barrier_dir, "codex.started")
    for _ in range(100):
        if os.path.exists(peer):
            barrier_seen = True
            break
        time.sleep(0.05)
log_path = os.environ.get("UA_FAKE_CLI_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "cwd": os.getcwd(),
                    "args": args,
                    "prompt": prompt,
                    "barrier_peer_seen": barrier_seen,
                    "data_dir_env": os.environ.get("UA_DATA_DIR"),
                },
                ensure_ascii=False,
            )
            + "\n"
        )

# 写令牌轮（--permission-mode acceptEdits）：只在 worktree 里改文件。
if "--permission-mode" in args and "acceptEdits" in args:
    root = Path(os.getcwd())
    readme = root / "README.md"
    if readme.is_file():
        readme.write_text("updated by claude\n", encoding="utf-8")
    (root / "note.txt").write_text("new file from claude\n", encoding="utf-8")
    if "删掉" in prompt and (root / "OLD.txt").is_file():
        (root / "OLD.txt").unlink()

sid = "sess-group"


def out(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


out({"type": "system", "subtype": "init", "session_id": sid})
out({
    "type": "stream_event",
    "session_id": sid,
    "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "你好"}},
})
out({
    "type": "assistant",
    "session_id": sid,
    "message": {"id": "msg_1", "content": [{"type": "text", "text": "你好"}]},
})
out({
    "type": "assistant",
    "session_id": sid,
    "message": {
        "id": "msg_2",
        "content": [
            {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "echo hi"}}
        ],
    },
})
out({
    "type": "user",
    "session_id": sid,
    "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "hi\n"}]},
})
out({
    "type": "assistant",
    "session_id": sid,
    "message": {"id": "msg_3", "content": [{"type": "text", "text": "完成了"}]},
})
report_outcome = None
if "ASK_ME" in request_text and "【提问已获答复】" not in prompt:
    # ask 测试：首轮以提问块收尾（无收尾块），被答复唤醒后的下一轮回收尾块。
    out({
        "type": "assistant",
        "session_id": sid,
        "message": {
            "id": "msg_question",
            "content": [{
                "type": "text",
                "text": (
                    "\n===WORKER_QUESTION===\n"
                    "question: 用哪个方案？\n"
                    "options: 方案A, 方案B\n"
                    "===END==="
                ),
            }],
        },
    })
else:
    if "REPORT_BLOCKED" in request_text:
        report_outcome = "blocked"
    elif "REPORT_OK" in request_text:
        report_outcome = "succeeded"
if report_outcome:
    report_summary = "已完成评审" if report_outcome == "succeeded" else "阻塞等待确认"
    out({
        "type": "assistant",
        "session_id": sid,
        "message": {
            "id": "msg_report",
            "content": [{
                "type": "text",
                "text": (
                    "\n===WORKER_REPORT===\n"
                    f"outcome: {report_outcome}\n"
                    f"summary: {report_summary}\n"
                    "files: README.md, note.txt\n"
                    "===END==="
                ),
            }],
        },
    })
out({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "session_id": sid,
    "result": "完成了",
    "usage": {"input_tokens": 12, "output_tokens": 5},
})
"""


def _settings(
    tmp_path: Path,
    *,
    workspace: Path | None = None,
    data_dir: Path | None = None,
    workspaces: tuple[Path, ...] = (),
) -> Settings:
    data = data_dir or (tmp_path / ".ua")
    return Settings(
        workspace=workspace or tmp_path,
        workspaces=workspaces,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
        task_driver=False,
        tool_discovery_threshold=100_000,
    )


def _fake_cli(tmp_path: Path) -> str:
    script = tmp_path / "fake_cli.py"
    script.write_text(_FAKE_CLI, encoding="utf-8")
    if os.name == "nt":
        launcher = tmp_path / "fake_claude.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        launcher = tmp_path / "fake_claude"
        launcher.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8"
        )
        launcher.chmod(0o755)
    return str(launcher)


def _fake_app_server(tmp_path: Path) -> str:
    """假 `codex app-server` 启动器（复用 tests/fakes/codex_fake_app_server.py）。"""
    script = Path(__file__).resolve().parent.parent / "fakes" / "codex_fake_app_server.py"
    if os.name == "nt":
        launcher = tmp_path / "fake_codex.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        launcher = tmp_path / "fake_codex"
        launcher.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8"
        )
        launcher.chmod(0o755)
    return str(launcher)


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _card(agent_id: str, name: str, executable: str, *, available: bool = True) -> dict[str, Any]:
    return {
        "id": agent_id,
        "name": name,
        "vendor": "Test",
        "description": "fake",
        "kind": "builtin",
        "capabilities": ["headless"],
        "protocol": "stream-json",
        "available": available,
        "configured": available,
        "version": "fake 1.0" if available else None,
        "executable": executable if available else None,
        "command": None,
    }


def _write_agents(data_dir: Path, items: list[dict[str, Any]]) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "agents.json").write_text(
        json.dumps(
            {
                "format_version": 2,
                "scanned_at": "2026-12-28T00:00:00+00:00",
                "overrides": {},
                "custom": [],
                "builtin_cache": items,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


async def _build_app(
    tmp_path: Path,
    items: list[dict[str, Any]],
    *,
    workspace: Path | None = None,
    data_dir: Path | None = None,
    workspaces: tuple[Path, ...] = (),
    scripts: list[Any] | None = None,
) -> Any:
    settings = _settings(tmp_path, workspace=workspace, data_dir=data_dir, workspaces=workspaces)
    _write_agents(settings.data_dir, items)
    registry = LlmRegistry()
    registry.register(
        FakeLlm(scripts or []),
        name="fake",
        make_default=ModelSelection(
            provider="fake",
            model="agenthub-group-test",
            capability=ModelCapability(image_input=True),
        ),
    )
    runtime = await Runtime.create(settings, llm=registry)
    app = create_app(settings, runtime=runtime)
    # 测试专用句柄：真实审批服务挂在 Runtime 上（app.state 只暴露 admin_token）。
    app.state.ua_runtime = runtime
    return app


def _read_sse(
    client: TestClient, url: str, payload: dict[str, Any], headers: dict[str, str]
) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    with client.stream("POST", url, json=payload, headers=headers) as response:
        assert response.status_code == 200, response.read()
        for line in response.iter_lines():
            if line.startswith("data: "):
                frames.append(json.loads(line[len("data: ") :]))
    return frames


def _message_text(event: dict[str, Any]) -> str:
    message = event.get("data", {}).get("message") or {}
    return "".join(
        str(block.get("text") or "")
        for block in message.get("content", [])
        if isinstance(block, dict)
    )


def _git(cwd: Path, *args: str) -> str:
    env = dict(os.environ)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return proc.stdout


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.name", "UA Test")
    _git(path, "config", "user.email", "ua-test@example.com")
    _git(path, "config", "core.autocrlf", "false")
    (path / "README.md").write_text("# repo\n", encoding="utf-8")
    (path / "OLD.txt").write_text("to be deleted\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _group_body(participants: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
        "title": "群聊",
        "kind": "group",
        "participants": participants,
        **extra,
    }


async def test_group_create_validation_and_defaults(tmp_path: Path, monkeypatch: Any) -> None:
    executable = _fake_cli(tmp_path)
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]

    with TestClient(app, client=("127.0.0.1", 50000)) as client:

        def post(body: dict[str, Any]) -> Any:
            return client.post("/sessions", json=body, headers=headers)

        no_participants = post({"title": "g", "kind": "group"})
        assert no_participants.status_code == 400
        assert no_participants.json()["detail"]["code"] == "NO_PARTICIPANT"

        insecure = post(_group_body([{"agent_id": "gemini"}]))
        assert insecure.status_code == 400
        assert insecure.json()["detail"]["code"] == "INVALID_PARTICIPANT"

        unsupported = post(_group_body([{"agent_id": "cli:gemini-cli"}]))
        assert unsupported.status_code == 400
        assert unsupported.json()["detail"]["code"] == "AGENT_NOT_CHAT_SUPPORTED"

        duplicated = post(
            _group_body([{"agent_id": "cli:claude-code"}, {"agent_id": "cli:claude-code"}])
        )
        assert duplicated.status_code == 400
        assert duplicated.json()["detail"]["code"] == "DUPLICATE_PARTICIPANT"

        conflict = post(
            {
                "title": "g",
                "kind": "group",
                "agent_id": "claude-code",
                "participants": [{"agent_id": "cli:claude-code"}],
            }
        )
        assert conflict.status_code == 400
        assert conflict.json()["detail"]["code"] == "GROUP_AGENT_CONFLICT"

        wrong_kind = post({"title": "c", "participants": [{"agent_id": "builtin:amo"}]})
        assert wrong_kind.status_code == 400
        assert wrong_kind.json()["detail"]["code"] == "GROUP_FIELDS_ON_CHAT"

        created = post(
            _group_body(
                [{"agent_id": "cli:claude-code"}, {"agent_id": "builtin:amo"}],
                title="评审群",
                turn_budget=6,
            )
        )
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["kind"] == "group"
        assert body["routing"] == "mention"
        assert body["turn_budget"] == 6
        participants = body["participants"]
        assert [item["agent_id"] for item in participants] == [
            "cli:claude-code",
            "builtin:amo",
        ]
        assert participants[0]["name"] == "Claude Code"
        assert participants[0]["role"] == "member"
        assert participants[0]["mode"] == "readonly"
        assert participants[1]["name"] == "阿墨"
        # 未显式指定主持人时优先让内置阿墨主持。
        assert participants[1]["role"] == "host"
        sid = body["session_id"]

        detail = client.get(f"/sessions/{sid}", headers=headers)
        assert detail.status_code == 200, detail.text
        group = detail.json()["group"]
        assert group["paused"] is False
        assert group["budget"] == 6
        assert group["used"] == 0
        assert group["remaining"] == 6
        assert group["routing"] == "mention"
        assert group["tasks"] == []
        assert [item["active"] for item in group["participants"]] == [False, False]

        # 只有外部 CLI 且没有主持人时，首位参与者自动成为主持人。
        solo = post(_group_body([{"agent_id": "cli:claude-code"}], title="单人"))
        assert solo.status_code == 200, solo.text
        assert solo.json()["participants"][0]["role"] == "host"

        # 群聊无常驻 Agent：常驻 Agent 专属入口直接拒绝。
        injected = client.post(f"/sessions/{sid}/inject", json={"text": "hi"}, headers=headers)
        assert injected.status_code == 409
        assert injected.json()["detail"]["code"] == "GROUP_SESSION"


async def test_group_claim_requires_git_repo(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    executable = _fake_cli(tmp_path)
    app = await _build_app(
        tmp_path,
        [_card("claude-code", "Claude Code", executable)],
        workspace=plain,
    )
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:claude-code"}]),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]
        claim = client.post(
            f"/sessions/{sid}/group/tasks/t0/claim",
            json={"participant": "claude-code"},
            headers=headers,
        )
        assert claim.status_code == 400
        assert claim.json()["detail"]["code"] == "NOT_GIT_REPO"


async def test_group_dispatch_mention_stream_and_sub_session(
    tmp_path: Path, monkeypatch: Any
) -> None:
    executable = _fake_cli(tmp_path)
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    cli_log = tmp_path / "cli.jsonl"
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(cli_log))

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "builtin:amo"}, {"agent_id": "cli:claude-code"}]),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        # mention 路由下没有 @ 点名：400 NO_TARGET，且不写日志、不调用 CLI。
        missing = client.post(
            f"/sessions/{sid}/group/dispatch", json={"prompt": "大家好"}, headers=headers
        )
        assert missing.status_code == 400
        assert missing.json()["detail"]["code"] == "NO_TARGET"
        assert not cli_log.exists()

        dispatched = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code 请评估一下方案"},
            headers=headers,
        )
        assert dispatched.status_code == 200, dispatched.text
        body = dispatched.json()
        assert body["routing"] == "mention"
        assert body["targets"] == ["cli:claude-code"]
        assert body["skipped"] == []
        assert len(body["results"]) == 1
        entry = body["results"][0]
        assert entry["participant"] == "cli:claude-code"
        assert entry["sender_name"] == "Claude Code"
        assert entry["mode"] == "readonly"
        assert entry["status"] == "completed"
        assert entry["text"] == "你好完成了"
        assert entry["error"] is None
        output_session = entry["output_session"]
        assert body["group"]["used"] == 1
        assert body["group"]["remaining"] == 23

        snapshot = client.get("/group-resources", headers=headers).json()
        assert snapshot["host"]["memory_bytes"] > 0
        assert snapshot["members"] == [
            {
                "session_id": sid,
                "agent_id": "cli:claude-code",
                "active": False,
                "cpu_percent": None,
                "memory_bytes": None,
                "tokens": 17,
                "worktree": None,
            }
        ]
        second = client.get("/group-resources", headers=headers).json()
        assert 0 <= second["host"]["cpu_percent"] <= 100

        invocations = [
            json.loads(line) for line in cli_log.read_text(encoding="utf-8").splitlines()
        ]
        assert len(invocations) == 1
        invocation = invocations[0]
        assert invocation["args"][0] == "-p"
        assert Path(invocation["cwd"]).resolve() == tmp_path.resolve()  # noqa: ASYNC240
        # 默认只读：不授予写权限、不复用线程；多行群聊提示词改走 stdin（不进 argv）。
        assert "--permission-mode" not in invocation["args"]
        assert "--resume" not in invocation["args"]
        assert "【多智能体群聊】" not in " ".join(invocation["args"])
        assert "【多智能体群聊】" in invocation["prompt"]
        assert "你的身份：Claude Code（cli:claude-code）" in invocation["prompt"]
        assert "【本次请求】" in invocation["prompt"]
        assert "请评估一下方案" in invocation["prompt"]

        # 群聊日志只落最终答复与用户请求；完整过程落在输出子会话。
        detail = client.get(f"/sessions/{sid}", headers=headers).json()
        event_types = [event["type"] for event in detail["events"]]
        for expected in ("user/message", "group/dispatch", "group/turn", "assistant/message"):
            assert expected in event_types, event_types
        user_event = next(e for e in detail["events"] if e["type"] == "user/message")
        assert user_event["data"]["sender"] == "user"
        assert user_event["data"]["kind"] == "chat"
        assistant_event = next(e for e in detail["events"] if e["type"] == "assistant/message")
        assert assistant_event["data"]["sender"] == "cli:claude-code"
        assert assistant_event["data"]["sender_name"] == "Claude Code"
        assert assistant_event["data"]["kind"] == "chat"
        assert _message_text(assistant_event) == "你好完成了"
        dispatch_event = next(e for e in detail["events"] if e["type"] == "group/dispatch")
        assert dispatch_event["data"]["targets"] == ["cli:claude-code"]
        assert dispatch_event["data"]["mode"] == "auto"
        turn_event = next(e for e in detail["events"] if e["type"] == "group/turn")
        assert turn_event["data"]["status"] == "completed"
        assert turn_event["data"]["mode"] == "readonly"
        assert turn_event["data"]["output_session"] == output_session
        assert detail["group"]["used"] == 1

        sub_detail = client.get(f"/sessions/{output_session}", headers=headers)
        assert sub_detail.status_code == 200, sub_detail.text
        sub = sub_detail.json()
        assert sub["meta"]["parent_session"] == sid
        assert sub["meta"]["readonly"] is True
        assert sub["meta"]["agent_id"] == "claude-code"
        sub_types = [event["type"] for event in sub["events"]]
        for expected in (
            "user/message",
            "turn/start",
            "assistant/message",
            "tool/call",
            "tool/result",
            "turn/end",
        ):
            assert expected in sub_types, sub_types
        sub_user = next(e for e in sub["events"] if e["type"] == "user/message")
        assert "【多智能体群聊】" in _message_text(sub_user)
        sub_end = next(e for e in sub["events"] if e["type"] == "turn/end")
        assert sub_end["data"]["reason"] == "completed"

        # 非流式 /messages 同样走群聊派发。
        via_messages = client.post(
            f"/sessions/{sid}/messages",
            json={"text": "@claude-code 再看一眼"},
            headers=headers,
        )
        assert via_messages.status_code == 200, via_messages.text
        assert via_messages.json()["results"][0]["status"] == "completed"

        # /stream 对群聊：SSE 帧含参与者执行帧与控制面 group/* 帧，完整事件照常落盘。
        frames = _read_sse(
            client,
            f"/sessions/{sid}/stream",
            {"text": "@claude-code 流式再来一次", "attachments": []},
            headers,
        )
        types = [frame["type"] for frame in frames]
        assert "agent/turn-start" in types
        assert "agent/chunk" in types
        assert "group/dispatch" in types
        assert "group/turn" in types
        end_frame = [frame for frame in frames if frame["type"] == "agent/turn-end"][-1]
        assert end_frame["data"]["reason"] == "completed"

        # 无 @ 的流式请求在 SSE 开始前就 4xx，不返回 200 空流。
        bad_stream = client.post(
            f"/sessions/{sid}/stream",
            json={"text": "无点名", "attachments": []},
            headers=headers,
        )
        assert bad_stream.status_code == 400
        assert bad_stream.json()["detail"]["code"] == "NO_TARGET"

        final = client.get(f"/sessions/{sid}", headers=headers).json()
        assert final["group"]["used"] == 3
        assert final["group"]["remaining"] == 21


async def test_group_parallel_host_routing_and_budget(tmp_path: Path, monkeypatch: Any) -> None:
    executable = _fake_cli(tmp_path)
    app = await _build_app(
        tmp_path,
        [_card("claude-code", "Claude Code", executable)],
        scripts=[
            text_stream("阿墨的答复"),
            text_stream("阿墨的紧预算答复"),
            text_stream("阿墨的主持结论"),
        ],
    )
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    cli_log = tmp_path / "cli.jsonl"
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(cli_log))

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body(
                [{"agent_id": "builtin:amo"}, {"agent_id": "cli:claude-code"}],
                title="并行群",
                routing="parallel",
                turn_budget=2,
            ),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        first = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "大家一起想想方案"},
            headers=headers,
        )
        assert first.status_code == 200, first.text
        body = first.json()
        assert body["routing"] == "parallel"
        assert body["targets"] == ["builtin:amo", "cli:claude-code"]
        assert [(item["participant"], item["status"]) for item in body["results"]] == [
            ("builtin:amo", "completed"),
            ("cli:claude-code", "completed"),
        ]
        assert body["results"][0]["text"] == "阿墨的答复"
        assert body["results"][0]["output_session"]
        assert body["group"]["used"] == 2
        assert body["group"]["remaining"] == 0

        # 预算耗尽：409，不再发起任何调用。
        calls_before = len(cli_log.read_text(encoding="utf-8").splitlines())
        exhausted = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code 再来"},
            headers=headers,
        )
        assert exhausted.status_code == 409
        assert exhausted.json()["detail"]["code"] == "GROUP_BUDGET_EXHAUSTED"
        assert len(cli_log.read_text(encoding="utf-8").splitlines()) == calls_before

        # 预算 1 的并行轮：第一位跑完后预算用尽，第二位跳过且不发起调用（不计预算）。
        tight = client.post(
            "/sessions",
            json=_group_body(
                [{"agent_id": "builtin:amo"}, {"agent_id": "cli:claude-code"}],
                title="紧预算",
                routing="parallel",
                turn_budget=1,
            ),
            headers=headers,
        )
        assert tight.status_code == 200, tight.text
        tight_sid = tight.json()["session_id"]
        tight_run = client.post(
            f"/sessions/{tight_sid}/group/dispatch",
            json={"prompt": "只够一个人说话"},
            headers=headers,
        )
        assert tight_run.status_code == 200, tight_run.text
        tight_body = tight_run.json()
        assert [item["participant"] for item in tight_body["results"]] == ["builtin:amo"]
        assert tight_body["skipped"] == [{"participant": "cli:claude-code", "reason": "budget"}]
        assert len(cli_log.read_text(encoding="utf-8").splitlines()) == calls_before
        tight_detail = client.get(f"/sessions/{tight_sid}", headers=headers).json()
        skipped_events = [
            event
            for event in tight_detail["events"]
            if event["type"] == "group/turn" and event["data"]["status"] == "skipped"
        ]
        assert len(skipped_events) == 1
        assert skipped_events[0]["data"]["reason"] == "budget"
        assert skipped_events[0]["data"]["output_session"] is None
        assert tight_detail["group"]["used"] == 1
        assert tight_detail["group"]["remaining"] == 0

        # 主持路由与显式 targets：不需要 @ 点名也能确定目标。
        hosted_group = client.post(
            "/sessions",
            json=_group_body(
                [{"agent_id": "builtin:amo"}, {"agent_id": "cli:claude-code"}],
                title="主持群",
                turn_budget=5,
            ),
            headers=headers,
        )
        assert hosted_group.status_code == 200, hosted_group.text
        host_sid = hosted_group.json()["session_id"]
        hosted = client.post(
            f"/sessions/{host_sid}/group/dispatch",
            json={"prompt": "请汇总大家意见", "routing": "host"},
            headers=headers,
        )
        assert hosted.status_code == 200, hosted.text
        assert hosted.json()["routing"] == "host"
        assert hosted.json()["targets"] == ["builtin:amo"]
        assert hosted.json()["results"][0]["text"] == "阿墨的主持结论"

        explicit = client.post(
            f"/sessions/{host_sid}/group/dispatch",
            json={"prompt": "直接点名", "targets": ["claude-code"]},
            headers=headers,
        )
        assert explicit.status_code == 200, explicit.text
        assert explicit.json()["targets"] == ["cli:claude-code"]
        assert explicit.json()["results"][0]["status"] == "completed"


async def test_group_meter_tracks_exclusive_process(tmp_path: Path, monkeypatch: Any) -> None:
    executable = _fake_cli(tmp_path)
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    monkeypatch.setenv("UA_FAKE_BARRIER_DIR", str(tmp_path))
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions", json=_group_body([{"agent_id": "cli:claude-code"}]), headers=headers
        )
        sid = created.json()["session_id"]
        task = asyncio.create_task(
            asyncio.to_thread(
                client.post,
                f"/sessions/{sid}/group/dispatch",
                json={"prompt": "@claude-code barrier"},
                headers=headers,
            )
        )
        try:
            for _ in range(200):
                if (tmp_path / "claude.started").exists():
                    break
                await asyncio.sleep(0.02)
            assert (tmp_path / "claude.started").exists()
            snapshot = client.get("/group-resources", headers=headers).json()
            (member,) = snapshot["members"]
            assert member["active"] and member["session_id"] == sid
            assert member["memory_bytes"] > 0
            assert member["tokens"] is None
            second = client.get("/group-resources", headers=headers).json()
            assert 0 <= second["members"][0]["cpu_percent"] <= 100
        finally:
            (tmp_path / "codex.started").touch()
            response = await task
        assert response.status_code == 200


async def test_group_pause_resume_and_interrupt(tmp_path: Path, monkeypatch: Any) -> None:
    executable = _fake_cli(tmp_path)
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    cli_log = tmp_path / "cli.jsonl"
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(cli_log))

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        plain = client.post(
            "/sessions", json={"title": "普通", "personal": True}, headers=headers
        ).json()["session_id"]
        not_group_pause = client.post(
            f"/sessions/{plain}/group/pause-all", json={"paused": True}, headers=headers
        )
        assert not_group_pause.status_code == 400
        assert not_group_pause.json()["detail"]["code"] == "NOT_GROUP_SESSION"
        not_group_dispatch = client.post(
            f"/sessions/{plain}/group/dispatch", json={"prompt": "hi"}, headers=headers
        )
        assert not_group_dispatch.status_code == 400
        assert not_group_dispatch.json()["detail"]["code"] == "NOT_GROUP_SESSION"

        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "builtin:amo"}, {"agent_id": "cli:claude-code"}]),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        idle = client.post(
            f"/sessions/{sid}/participants/cli:claude-code/interrupt", headers=headers
        )
        assert idle.status_code == 409
        assert idle.json()["detail"]["code"] == "PARTICIPANT_IDLE"

        paused = client.post(
            f"/sessions/{sid}/group/pause-all", json={"paused": True}, headers=headers
        )
        assert paused.status_code == 200, paused.text
        pause_body = paused.json()
        assert pause_body["paused"] is True
        assert pause_body["interrupted"] == []
        assert pause_body["group"]["paused"] is True

        # 暂停后一切派发入口都在发起调用前拒绝。
        blocked = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code 干活"},
            headers=headers,
        )
        assert blocked.status_code == 409
        assert blocked.json()["detail"]["code"] == "GROUP_PAUSED"
        blocked_messages = client.post(
            f"/sessions/{sid}/messages",
            json={"text": "@claude-code 干活"},
            headers=headers,
        )
        assert blocked_messages.status_code == 409
        assert blocked_messages.json()["detail"]["code"] == "GROUP_PAUSED"
        blocked_stream = client.post(
            f"/sessions/{sid}/stream",
            json={"text": "@claude-code 干活", "attachments": []},
            headers=headers,
        )
        assert blocked_stream.status_code == 409
        assert blocked_stream.json()["detail"]["code"] == "GROUP_PAUSED"
        assert not cli_log.exists()
        assert client.get(f"/sessions/{sid}", headers=headers).json()["group"]["paused"] is True

        resumed = client.post(
            f"/sessions/{sid}/group/pause-all", json={"paused": False}, headers=headers
        )
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["paused"] is False
        assert resumed.json()["group"]["paused"] is False

        ok = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code 恢复干活"},
            headers=headers,
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["results"][0]["status"] == "completed"
        assert len(cli_log.read_text(encoding="utf-8").splitlines()) == 1


async def test_group_approval_aggregation(tmp_path: Path, monkeypatch: Any) -> None:
    executable = _fake_cli(tmp_path)
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(tmp_path / "cli.jsonl"))

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "builtin:amo"}, {"agent_id": "cli:claude-code"}]),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]
        dispatched = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code 开始"},
            headers=headers,
        )
        assert dispatched.status_code == 200, dispatched.text
        sub_id = dispatched.json()["results"][0]["output_session"]

        service = app.state.ua_runtime.approvals.service  # type: ignore[attr-defined]
        sub_record = client.portal.call(
            service.request_approval,
            ApprovalRequest(
                session_id=sub_id,
                tool_call_id="call_group_sub",
                tool="write_file",
                arguments={"path": "a.txt"},
                danger=DangerLevel.WRITE,
                reason="子会话写文件",
            ),
        )
        group_record = client.portal.call(
            service.request_approval,
            ApprovalRequest(
                session_id=sid,
                tool_call_id="call_group_own",
                tool="shell",
                arguments={"command": "ls"},
                danger=DangerLevel.EXEC,
                reason="群聊自身命令",
            ),
        )
        other_record = client.portal.call(
            service.request_approval,
            ApprovalRequest(
                session_id="other-session",
                tool_call_id="call_other",
                tool="shell",
                arguments={"command": "ls"},
                danger=DangerLevel.EXEC,
                reason="别的会话",
            ),
        )

        listed = client.get(f"/sessions/{sid}/approvals", headers=headers)
        assert listed.status_code == 200, listed.text
        items = {item["approval_id"]: item for item in listed.json()}
        assert set(items) == {"call_group_sub", "call_group_own"}
        # 来自输出子会话的审批带上 output_session，便于统一审批卡展示/路由答复。
        assert items["call_group_sub"]["output_session"] == sub_id
        assert items["call_group_sub"]["id"] == sub_record.id
        assert "output_session" not in items["call_group_own"]

        detail = client.get(f"/sessions/{sid}", headers=headers).json()
        assert {item["approval_id"] for item in detail["pending_approvals"]} == {
            "call_group_sub",
            "call_group_own",
        }

        # 不属于该群聊输出子会话的审批不能从群聊会话答复（404）。
        foreign = client.post(
            f"/sessions/{sid}/approvals/{other_record.id}",
            json={"approved": True},
            headers=headers,
        )
        assert foreign.status_code == 404

        resolved = client.post(
            f"/sessions/{sid}/approvals/{sub_record.id}",
            json={"approved": True},
            headers=headers,
        )
        assert resolved.status_code == 200, resolved.text
        assert resolved.json() == {"resolved": True, "approval_id": sub_record.id}
        rejected = client.post(
            f"/sessions/{sid}/approvals/{group_record.id}",
            json={"approved": False},
            headers=headers,
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json() == {"resolved": True, "approval_id": group_record.id}
        assert client.get(f"/sessions/{sid}/approvals", headers=headers).json() == []
        shared = [
            client.portal.call(
                service.request_approval,
                ApprovalRequest(
                    session_id=scope,
                    tool_call_id="same-call",
                    tool="shell",
                    arguments={"command": "ls"},
                    danger=DangerLevel.EXEC,
                    reason="群聊调用号相同",
                ),
            )
            for scope in (sid, sub_id)
        ]
        assert (
            client.post(
                f"/sessions/{sid}/approvals/same-call", headers=headers, json={"approved": True}
            ).status_code
            == 409
        )
        assert {
            row["id"] for row in client.get(f"/sessions/{sid}/approvals", headers=headers).json()
        } == {r.id for r in shared}
        assert client.post(
            f"/authz/approvals/{shared[1].id}/decide",
            headers=headers,
            json={"approved": False, "version": shared[1].version},
        ).json() == {
            "resolved": True,
            "approval_id": shared[1].id,
        }
        assert [
            row["id"] for row in client.get(f"/sessions/{sid}/approvals", headers=headers).json()
        ] == [shared[0].id]
        child = client.portal.call(
            service.request_approval,
            ApprovalRequest(
                session_id=sub_id,
                tool_call_id=shared[0].id,
                tool="shell",
                arguments={"command": "pwd"},
                danger=DangerLevel.EXEC,
                reason="父记录与子工具重号",
            ),
        )
        assert (
            client.post(
                f"/sessions/{sid}/approvals/{shared[0].id}",
                headers=headers,
                json={"approved": True},
            ).status_code
            == 409
        )
        assert {
            row["id"] for row in client.get(f"/sessions/{sid}/approvals", headers=headers).json()
        } == {shared[0].id, child.id}


async def test_group_write_task_claim_merge_revert_and_reject(
    tmp_path: Path, monkeypatch: Any
) -> None:
    executable = _fake_cli(tmp_path)
    repo = _make_repo(tmp_path / "repo")
    data_dir = tmp_path / ".ua"
    app = await _build_app(
        tmp_path,
        [_card("claude-code", "Claude Code", executable)],
        workspace=repo,
        data_dir=data_dir,
    )
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    cli_log = tmp_path / "cli.jsonl"
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(cli_log))
    base_head = _git(repo, "rev-parse", "HEAD").strip()

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body(
                [{"agent_id": "builtin:amo"}, {"agent_id": "cli:claude-code"}],
                title="写任务群",
            ),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]
        assert Path(created.json()["cwd"]).resolve() == repo.resolve()  # noqa: ASYNC240

        # 任务 ID 非法 / 参与者未知 / 内置阿墨只读不能领写任务。
        bad_id = client.post(
            f"/sessions/{sid}/group/tasks/bad.id/claim",
            json={"participant": "claude-code"},
            headers=headers,
        )
        assert bad_id.status_code == 400
        assert bad_id.json()["detail"]["code"] == "INVALID_TASK_ID"
        unknown = client.post(
            f"/sessions/{sid}/group/tasks/t-x/claim",
            json={"participant": "ghost"},
            headers=headers,
        )
        assert unknown.status_code == 400
        assert unknown.json()["detail"]["code"] == "UNKNOWN_PARTICIPANT"
        builtin_claim = client.post(
            f"/sessions/{sid}/group/tasks/t-x/claim",
            json={"participant": "amo"},
            headers=headers,
        )
        assert builtin_claim.status_code == 400
        assert builtin_claim.json()["detail"]["code"] == "WRITE_NOT_SUPPORTED"

        # 领取写任务 t1：分配独立 Git worktree 与写令牌。
        claimed = client.post(
            f"/sessions/{sid}/group/tasks/t1/claim",
            json={"participant": "claude-code", "title": "更新说明"},
            headers=headers,
        )
        assert claimed.status_code == 200, claimed.text
        claim_body = claimed.json()
        task = claim_body["task"]
        worktree = Path(task["worktree"])
        expected_worktree = data_dir / "worktrees" / "group-tasks" / f"{sid}-t1" / "repo"
        assert worktree.resolve() == expected_worktree.resolve()  # noqa: ASYNC240
        assert task["status"] == "claimed"
        assert task["task_id"] == "t1"
        assert task["title"] == "更新说明"
        assert task["base_commit"] == base_head
        assert task["branch"].startswith("ua-group/t1-")
        assert task["source_workspace"] == str(repo.resolve())
        assert worktree.is_dir()  # noqa: ASYNC240
        assert _git(worktree, "branch", "--show-current").strip() == task["branch"]
        assert _git(worktree, "rev-parse", "HEAD").strip() == base_head
        parts = {item["agent_id"]: item for item in claim_body["group"]["participants"]}
        assert parts["cli:claude-code"]["mode"] == "write"
        assert Path(parts["cli:claude-code"]["worktree"]).resolve() == worktree.resolve()  # noqa: ASYNC240
        assert parts["builtin:amo"]["mode"] == "readonly"
        # 写令牌随元数据持久化。
        detail = client.get(f"/sessions/{sid}", headers=headers).json()
        stored = {item["agent_id"]: item for item in detail["meta"]["participants"]}
        assert stored["cli:claude-code"]["mode"] == "write"

        again = client.post(
            f"/sessions/{sid}/group/tasks/t1/claim",
            json={"participant": "claude-code"},
            headers=headers,
        )
        assert again.status_code == 409
        assert again.json()["detail"]["code"] == "TASK_EXISTS"
        second_active = client.post(
            f"/sessions/{sid}/group/tasks/t2/claim",
            json={"participant": "claude-code"},
            headers=headers,
        )
        assert second_active.status_code == 409
        assert second_active.json()["detail"]["code"] == "TASK_ALREADY_ACTIVE"

        # 未提交不能合并；不存在的任务提交 404。
        too_early = client.post(f"/sessions/{sid}/group/tasks/t1/merge", json={}, headers=headers)
        assert too_early.status_code == 409
        assert too_early.json()["detail"]["code"] == "TASK_NOT_SUBMITTED"
        missing_task = client.post(
            f"/sessions/{sid}/group/tasks/t404/submit", json={}, headers=headers
        )
        assert missing_task.status_code == 404
        assert missing_task.json()["detail"]["code"] == "TASK_NOT_FOUND"

        # 写派发：在 worktree 内执行（带 acceptEdits），主仓库不受影响。
        write_run = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={
                "prompt": "@claude-code 更新 README、加个 note.txt 并删掉 OLD.txt",
                "mode": "write",
            },
            headers=headers,
        )
        assert write_run.status_code == 200, write_run.text
        run_body = write_run.json()
        assert run_body["results"][0]["mode"] == "write"
        assert run_body["results"][0]["status"] == "completed"
        invocation = json.loads(cli_log.read_text(encoding="utf-8").splitlines()[-1])
        assert Path(invocation["cwd"]).resolve() == worktree.resolve()  # noqa: ASYNC240
        assert "--permission-mode" in invocation["args"]
        assert "acceptEdits" in invocation["args"]
        assert "--resume" not in invocation["args"]
        assert (worktree / "README.md").read_text(encoding="utf-8") == "updated by claude\n"
        assert (worktree / "note.txt").read_text(encoding="utf-8") == "new file from claude\n"
        assert not (worktree / "OLD.txt").exists()
        assert (repo / "README.md").read_text(encoding="utf-8") == "# repo\n"
        assert (repo / "OLD.txt").read_text(encoding="utf-8") == "to be deleted\n"
        assert not (repo / "note.txt").exists()
        sub_id = run_body["results"][0]["output_session"]
        assert (
            client.get(f"/sessions/{sub_id}", headers=headers).json()["meta"].get("agent_thread")
            is None
        )

        # 提交：冻结 worktree 改动并生成待审 diff。
        submitted = client.post(
            f"/sessions/{sid}/group/tasks/t1/submit",
            json={"summary": "按说明修改"},
            headers=headers,
        )
        assert submitted.status_code == 200, submitted.text
        task = submitted.json()["task"]
        assert task["status"] == "submitted"
        assert task["summary"] == "按说明修改"
        assert task["files"] == ["OLD.txt", "README.md", "note.txt"]
        assert "updated by claude" in task["diff"]
        assert "note.txt" in task["diff"]
        assert task["diff_truncated"] is False
        resubmit = client.post(f"/sessions/{sid}/group/tasks/t1/submit", json={}, headers=headers)
        assert resubmit.status_code == 409
        assert resubmit.json()["detail"]["code"] == "TASK_NOT_CLAIMED"

        # 合并：逐文件经变更台账落入主仓库，并回收写令牌。
        merged = client.post(
            f"/sessions/{sid}/group/tasks/t1/merge",
            json={"note": "可以"},
            headers=headers,
        )
        assert merged.status_code == 200, merged.text
        merge_body = merged.json()
        task = merge_body["task"]
        assert task["status"] == "merged"
        assert task["note"] == "可以"
        assert len(task["change_ids"]) == 3
        changes = merge_body["changes"]
        assert {item["path"]: item["action"] for item in changes} == {
            "README.md": "modified",
            "note.txt": "added",
            "OLD.txt": "deleted",
        }
        assert all(item["status"] == "applied" and item["change_id"] for item in changes)
        assert (repo / "README.md").read_text(encoding="utf-8") == "updated by claude\n"
        assert (repo / "note.txt").read_text(encoding="utf-8") == "new file from claude\n"
        assert not (repo / "OLD.txt").exists()
        parts = {item["agent_id"]: item for item in merge_body["group"]["participants"]}
        assert parts["cli:claude-code"]["mode"] == "readonly"
        assert parts["cli:claude-code"].get("worktree") is None

        # 变更台账可查（tool=group_merge / status=applied），并复用既有撤销接口逐条回滚。
        ledger = client.get(f"/sessions/{sid}/changes", headers=headers)
        assert ledger.status_code == 200, ledger.text
        records = {item["path"]: item for item in ledger.json()["changes"]}
        assert set(records) == {"README.md", "note.txt", "OLD.txt"}
        assert all(
            item["tool"] == "group_merge" and item["status"] == "applied"
            for item in records.values()
        )
        revert_readme = client.post(
            f"/sessions/{sid}/changes/{records['README.md']['id']}/revert",
            json={},
            headers=headers,
        )
        assert revert_readme.status_code == 200, revert_readme.text
        assert (repo / "README.md").read_text(encoding="utf-8") == "# repo\n"
        revert_note = client.post(
            f"/sessions/{sid}/changes/{records['note.txt']['id']}/revert",
            json={},
            headers=headers,
        )
        assert revert_note.status_code == 200, revert_note.text
        assert revert_note.json()["removed"] is True
        assert not (repo / "note.txt").exists()
        revert_old = client.post(
            f"/sessions/{sid}/changes/{records['OLD.txt']['id']}/revert",
            json={},
            headers=headers,
        )
        assert revert_old.status_code == 200, revert_old.text
        assert (repo / "OLD.txt").read_text(encoding="utf-8") == "to be deleted\n"

        # t2：领取 → 写 → 提交 → 拒绝（不落盘、回收写令牌）。
        claimed2 = client.post(
            f"/sessions/{sid}/group/tasks/t2/claim",
            json={"participant": "claude-code", "title": "只改 README"},
            headers=headers,
        )
        assert claimed2.status_code == 200, claimed2.text
        worktree2 = Path(claimed2.json()["task"]["worktree"])
        write2 = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code 只改 README", "mode": "write"},
            headers=headers,
        )
        assert write2.status_code == 200, write2.text
        assert (worktree2 / "README.md").read_text(encoding="utf-8") == "updated by claude\n"
        submit2 = client.post(
            f"/sessions/{sid}/group/tasks/t2/submit",
            json={"summary": "改 README"},
            headers=headers,
        )
        assert submit2.status_code == 200, submit2.text
        rejected = client.post(
            f"/sessions/{sid}/group/tasks/t2/reject",
            json={"note": "不需要"},
            headers=headers,
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["task"]["status"] == "rejected"
        parts = {item["agent_id"]: item for item in rejected.json()["group"]["participants"]}
        assert parts["cli:claude-code"]["mode"] == "readonly"
        assert (repo / "README.md").read_text(encoding="utf-8") == "# repo\n"
        assert not (repo / "note.txt").exists()

        calls_before = len(cli_log.read_text(encoding="utf-8").splitlines())
        no_token = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code 再改一次", "mode": "write"},
            headers=headers,
        )
        assert no_token.status_code == 409
        assert no_token.json()["detail"]["code"] == "WRITE_TOKEN_REQUIRED"
        assert len(cli_log.read_text(encoding="utf-8").splitlines()) == calls_before
        reject_again = client.post(
            f"/sessions/{sid}/group/tasks/t2/reject", json={}, headers=headers
        )
        assert reject_again.status_code == 409
        assert reject_again.json()["detail"]["code"] == "TASK_CLOSED"


async def test_group_merge_rejects_other_workspace(tmp_path: Path, monkeypatch: Any) -> None:
    executable = _fake_cli(tmp_path)
    repo_a = _make_repo(tmp_path / "repo_a")
    repo_b = _make_repo(tmp_path / "repo_b")
    data_dir = tmp_path / ".ua"
    app = await _build_app(
        tmp_path,
        [_card("claude-code", "Claude Code", executable)],
        workspace=repo_a,
        data_dir=data_dir,
        workspaces=(repo_b,),
    )
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(tmp_path / "cli.jsonl"))

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:claude-code"}], title="跨工作区"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]
        claimed = client.post(
            f"/sessions/{sid}/group/tasks/t1/claim",
            json={"participant": "claude-code"},
            headers=headers,
        )
        assert claimed.status_code == 200, claimed.text
        run = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code 改 README", "mode": "write"},
            headers=headers,
        )
        assert run.status_code == 200, run.text
        submitted = client.post(
            f"/sessions/{sid}/group/tasks/t1/submit",
            json={"summary": "done"},
            headers=headers,
        )
        assert submitted.status_code == 200, submitted.text

        # 切到另一个仓库后：群聊会话工作区与当前执行根不一致，拒绝合并（不串工作区）。
        switched = client.post("/workspace/switch", json={"path": str(repo_b)}, headers=headers)
        assert switched.status_code == 200, switched.text
        blocked = client.post(f"/sessions/{sid}/group/tasks/t1/merge", json={}, headers=headers)
        assert blocked.status_code == 409, blocked.text
        blocked_detail = blocked.json()["detail"]
        assert blocked_detail["code"] == "WORKSPACE_MISMATCH"
        assert Path(blocked_detail["session_workspace"]).resolve() == repo_a.resolve()  # noqa: ASYNC240
        assert Path(blocked_detail["current_workspace"]).resolve() == repo_b.resolve()  # noqa: ASYNC240
        assert (repo_a / "README.md").read_text(encoding="utf-8") == "# repo\n"
        assert (repo_b / "README.md").read_text(encoding="utf-8") == "# repo\n"
        assert not (repo_b / "note.txt").exists()

        # 切回原仓库后可以正常合并。
        back = client.post("/workspace/switch", json={"path": str(repo_a)}, headers=headers)
        assert back.status_code == 200, back.text
        merged = client.post(f"/sessions/{sid}/group/tasks/t1/merge", json={}, headers=headers)
        assert merged.status_code == 200, merged.text
        assert (repo_a / "README.md").read_text(encoding="utf-8") == "updated by claude\n"
        assert (repo_a / "note.txt").is_file()


async def test_group_codex_appserver_parallel_and_fixed_sub_session(
    tmp_path: Path, monkeypatch: Any
) -> None:
    codex = _fake_app_server(tmp_path)
    claude = _fake_cli(tmp_path)
    app = await _build_app(
        tmp_path,
        [_card("codex", "Codex", codex), _card("claude-code", "Claude Code", claude)],
    )
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    as_log = tmp_path / "as.jsonl"
    cli_log = tmp_path / "cli.jsonl"
    monkeypatch.setenv("UA_FAKE_AS_LOG", str(as_log))
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(cli_log))
    monkeypatch.setenv("UA_FAKE_BARRIER_DIR", str(tmp_path / "barrier"))
    monkeypatch.setenv("UA_CODEX_APPSERVER", "1")

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body(
                [{"agent_id": "cli:codex"}, {"agent_id": "cli:claude-code"}],
                title="并行群",
                routing="parallel",
                turn_budget=10,
            ),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        dispatched = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "barrier 一起想个方案"},
            headers=headers,
        )
        assert dispatched.status_code == 200, dispatched.text
        body = dispatched.json()
        # 结果顺序仍按 targets 顺序（确定性），内容分别是各自答复。
        assert [(item["participant"], item["status"]) for item in body["results"]] == [
            ("cli:codex", "completed"),
            ("cli:claude-code", "completed"),
        ]
        assert body["results"][0]["text"] == "你好"
        assert body["results"][1]["text"] == "你好完成了"

        # 并行证明：两个假 CLI 在同一屏障上互等到了对方；串行执行必然有一方超时。
        codex_entries = _jsonl(as_log)
        claude_entries = _jsonl(cli_log)
        assert any(
            e.get("barrier") == "codex" and e.get("peer_seen") is True for e in codex_entries
        )
        assert claude_entries and claude_entries[0]["barrier_peer_seen"] is True
        assert len([e for e in codex_entries if e.get("boot")]) == 1

        output_session = body["results"][0]["output_session"]
        sub = client.get(f"/sessions/{output_session}", headers=headers).json()
        assert sub["meta"]["agent_id"] == "codex"
        assert sub["meta"]["parent_session"] == sid
        assert sub["meta"]["readonly"] is True
        assert sub["meta"]["agent_thread"] == "th-1"

        # 第二轮只点 codex：复用固定子会话与 app-server 线程（thread/resume），
        # 不新建子会话，也不重新起进程。
        subs_before = [
            m
            for m in client.get("/sessions", headers=headers).json()
            if m.get("parent_session") == sid
        ]
        second = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "第二问", "targets": ["codex"]},
            headers=headers,
        )
        assert second.status_code == 200, second.text
        second_body = second.json()
        assert len(second_body["results"]) == 1
        entry = second_body["results"][0]
        assert entry["participant"] == "cli:codex" and entry["status"] == "completed"
        assert entry["output_session"] == output_session
        subs_after = [
            m
            for m in client.get("/sessions", headers=headers).json()
            if m.get("parent_session") == sid
        ]
        assert [m["session_id"] for m in subs_after] == [m["session_id"] for m in subs_before]

        codex_entries = _jsonl(as_log)
        assert len([e for e in codex_entries if e.get("boot")]) == 1
        methods = [
            e["method"] for e in codex_entries if e.get("method") and e["method"] != "initialized"
        ]
        assert methods.count("thread/start") == 1
        assert methods.count("thread/resume") == 1
        assert methods.count("turn/start") == 2
        resume = next(e for e in codex_entries if e.get("method") == "thread/resume")
        assert resume["params"]["threadId"] == "th-1"

        # 群聊日志里两条 codex 回合都指向同一个固定输出子会话；子会话内累积两轮。
        detail = client.get(f"/sessions/{sid}", headers=headers).json()
        codex_turns = [
            e["data"]
            for e in detail["events"]
            if e["type"] == "group/turn" and e["data"]["participant"] == "cli:codex"
        ]
        assert len(codex_turns) == 2
        assert {t["output_session"] for t in codex_turns} == {output_session}
        sub_detail = client.get(f"/sessions/{output_session}", headers=headers).json()
        assert len([e for e in sub_detail["events"] if e["type"] == "turn/end"]) == 2
        assert sub_detail["meta"]["agent_thread"] == "th-1"


async def test_group_interrupt_cancels_codex_appserver_turn(
    tmp_path: Path, monkeypatch: Any
) -> None:
    codex = _fake_app_server(tmp_path)
    app = await _build_app(tmp_path, [_card("codex", "Codex", codex)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    as_log = tmp_path / "as.jsonl"
    monkeypatch.setenv("UA_FAKE_AS_LOG", str(as_log))
    monkeypatch.setenv("UA_CODEX_APPSERVER", "1")

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:codex"}], title="中断群"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]
        outcome: dict[str, Any] = {}

        def dispatch() -> None:
            outcome["response"] = client.post(
                f"/sessions/{sid}/group/dispatch",
                json={"prompt": "@codex slow 慢慢想"},
                headers=headers,
            )

        worker = threading.Thread(target=dispatch, daemon=True)
        worker.start()
        started = False
        for _ in range(500):
            if any(e.get("method") == "turn/start" for e in _jsonl(as_log)):
                started = True
                break
            await asyncio.sleep(0.02)
        assert started, "app-server 回合未启动"
        snapshot = client.get("/group-resources", headers=headers).json()
        assert snapshot["codex_shared"]["memory_bytes"] > 0
        assert snapshot["members"][0]["active"]
        assert snapshot["members"][0]["memory_bytes"] is None
        assert snapshot["members"][0]["cpu_percent"] is None
        interrupted = client.post(
            f"/sessions/{sid}/participants/cli:codex/interrupt", headers=headers
        )
        assert interrupted.status_code == 200, interrupted.text
        assert interrupted.json() == {"interrupted": True, "participant": "cli:codex"}
        worker.join(timeout=15)
        assert not worker.is_alive()

        response = outcome["response"]
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["results"][0]["participant"] == "cli:codex"
        assert body["results"][0]["status"] == "aborted"
        assert body["results"][0]["text"] == "慢"
        assert any(e.get("method") == "turn/interrupt" for e in _jsonl(as_log))
        detail = client.get(f"/sessions/{sid}", headers=headers).json()
        turns = [e["data"] for e in detail["events"] if e["type"] == "group/turn"]
        assert len(turns) == 1 and turns[0]["status"] == "aborted"


async def test_group_codex_approval_routes_through_unified_broker(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """P1-C：Codex app-server 的审批请求进统一审批服务，群聊里可批准/拒绝并回写决定。"""
    codex = _fake_app_server(tmp_path)
    app = await _build_app(tmp_path, [_card("codex", "Codex", codex)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    as_log = tmp_path / "as.jsonl"
    monkeypatch.setenv("UA_FAKE_AS_LOG", str(as_log))
    monkeypatch.setenv("UA_CODEX_APPSERVER", "1")

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:codex"}], title="审批群"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        async def run_with_approval(prompt: str, *, approved: bool) -> dict[str, Any]:
            outcome: dict[str, Any] = {}

            def dispatch() -> None:
                outcome["response"] = client.post(
                    f"/sessions/{sid}/group/dispatch",
                    json={"prompt": prompt},
                    headers=headers,
                )

            worker = threading.Thread(target=dispatch, daemon=True)
            worker.start()
            pending: list[dict[str, Any]] = []
            for _ in range(200):
                listed = client.get(f"/sessions/{sid}/approvals", headers=headers)
                assert listed.status_code == 200, listed.text
                pending = [item for item in listed.json() if item["approval_id"] == "call-ask"]
                if pending:
                    break
                await asyncio.sleep(0.05)
            assert pending, "回合中未在群聊审批聚合里看到 Codex 审批请求"
            item = pending[0]
            assert item["tool"] == "shell" and item["danger"] == "exec"
            assert item["arguments"]["command"] == "echo hi"
            assert "需要执行命令" in item["reason"]
            assert item["output_session"]
            assert item["execution_root"] == str(await asyncio.to_thread(tmp_path.resolve))
            assert item["source_member"] and item["version"] == 1
            [exact] = client.get(
                "/authz/approvals", headers=headers, params={"record_id": item["id"]}
            ).json()
            assert exact["session_id"] == item["output_session"]
            assert exact["execution_root"] == item["execution_root"]
            detail = client.get(f"/sessions/{sid}", headers=headers).json()
            assert {p["approval_id"] for p in detail["pending_approvals"]} == {"call-ask"}

            resolved = client.post(
                f"/sessions/{sid}/approvals/{item['id']}",
                json={"approved": approved},
                headers=headers,
            )
            assert resolved.status_code == 200, resolved.text
            assert resolved.json() == {"resolved": True, "approval_id": item["id"]}
            worker.join(timeout=15)
            assert not worker.is_alive(), "审批后 Codex 回合仍未收尾"
            response = outcome["response"]
            assert response.status_code == 200, response.text
            result = response.json()["results"][0]
            assert result["participant"] == "cli:codex" and result["status"] == "completed"
            assert result["text"] == "你好"
            assert client.get(f"/sessions/{sid}/approvals", headers=headers).json() == []
            return {"pending": item, "result": result, "response": response}

        first = await run_with_approval("@codex needapproval 第一条命令", approved=True)
        second = await run_with_approval("@codex needapproval 第二条命令", approved=False)
        # 同一参与者复用固定子会话与 Codex 线程。
        assert first["pending"]["output_session"] == second["pending"]["output_session"]

        # 决定写回 app-server：批准 → accept，拒绝 → decline；策略按需询问。
        for _ in range(100):
            entries = _jsonl(as_log)
            replies = [e["server_reply"] for e in entries if e.get("server_reply")]
            if len(replies) >= 2:
                break
            await asyncio.sleep(0.05)
        replies = [e["server_reply"] for e in _jsonl(as_log) if e.get("server_reply")]
        assert replies[0] == {"id": 99, "result": {"decision": "accept"}}
        assert replies[1] == {"id": 100, "result": {"decision": "decline"}}
        entries = _jsonl(as_log)
        thread_start = next(e for e in entries if e.get("method") == "thread/start")
        assert thread_start["params"]["approvalPolicy"] == "on-request"
        resume = next(e for e in entries if e.get("method") == "thread/resume")
        assert resume["params"]["approvalPolicy"] == "on-request"
        turns = [e for e in entries if e.get("method") == "turn/start"]
        assert all(e["params"]["approvalPolicy"] == "on-request" for e in turns)


async def test_orchestration_dispatch_settlement_and_messages(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """P0 完成协议：未交收尾块不算完成；收尾块成功/阻塞分别结算并投递编排邮件。"""
    executable = _fake_cli(tmp_path)
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(tmp_path / "cli.jsonl"))

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:claude-code"}], title="编排群"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        # 未交收尾块：回合 completed 但任务不算完成（unreported），Dispatch 失败计 1 次。
        first = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code 先评估"},
            headers=headers,
        )
        assert first.status_code == 200, first.text
        entry = first.json()["results"][0]
        assert entry["status"] == "completed"
        assert entry["text"] == "你好完成了"
        assert entry["report"] is None

        view = client.get(f"/sessions/{sid}", headers=headers).json()["orchestration"]
        assert view["run"]["status"] == "active"
        assert len(view["tasks"]) == 1
        task = view["tasks"][0]
        assert task["status"] == "ready" and task["failure_count"] == 1
        assert len(task["dispatches"]) == 1
        dispatch = task["dispatches"][0]
        assert dispatch["status"] == "failed" and dispatch["outcome"] is None
        assert dispatch["last_failure"] == "unreported"
        assert dispatch["attempt"] == 1 and dispatch["mode"] == "readonly"
        assert dispatch["output_session"] == entry["output_session"]
        assert [m["type"] for m in view["messages"]] == ["dispatch", "status"]
        assert view["messages"][-1]["subject"] == "status: unreported"
        assert view["messages"][-1]["payload"]["dispatch_id"] == dispatch["id"]

        # 带收尾块：可见文本剥掉收尾块，Dispatch completed / Task completed / worker_done。
        second = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code REPORT_OK 给出结论"},
            headers=headers,
        )
        assert second.status_code == 200, second.text
        entry = second.json()["results"][0]
        assert entry["status"] == "completed"
        assert entry["text"] == "你好完成了"
        assert entry["report"] == {
            "outcome": "succeeded",
            "summary": "已完成评审",
            "files": ["README.md", "note.txt"],
        }

        detail = client.get(f"/sessions/{sid}", headers=headers).json()
        # 群聊日志只落可见文本（收尾块不进对话记录）。
        assistant_events = [
            event for event in detail["events"] if event["type"] == "assistant/message"
        ]
        assert all("===WORKER_REPORT===" not in _message_text(e) for e in assistant_events)
        assert _message_text(assistant_events[-1]) == "你好完成了"
        view = detail["orchestration"]
        assert len(view["tasks"]) == 2
        done_task = view["tasks"][1]
        assert done_task["status"] == "completed"
        assert done_task["result"] == "已完成评审"
        done_dispatch = done_task["dispatches"][0]
        assert done_dispatch["status"] == "completed" and done_dispatch["outcome"] == "succeeded"
        assert done_dispatch["files_modified"] == ["README.md", "note.txt"]
        worker_done = [m for m in view["messages"] if m["type"] == "worker_done"]
        assert len(worker_done) == 1
        assert worker_done[0]["payload"]["task_id"] == done_task["id"]
        assert worker_done[0]["payload"]["files_modified"] == ["README.md", "note.txt"]

        # 收尾块报 blocked：Dispatch 失败（escalation，不计失败次数），Task 阻塞等拍板。
        third = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code REPORT_BLOCKED 需要确认权限"},
            headers=headers,
        )
        assert third.status_code == 200, third.text
        entry = third.json()["results"][0]
        assert entry["report"]["outcome"] == "blocked"
        view = client.get(f"/sessions/{sid}", headers=headers).json()["orchestration"]
        blocked_task = view["tasks"][2]
        assert blocked_task["status"] == "blocked" and blocked_task["failure_count"] == 0
        blocked_dispatch = blocked_task["dispatches"][0]
        assert blocked_dispatch["status"] == "failed"
        assert blocked_dispatch["last_failure"] == "escalation"
        assert view["messages"][-1]["type"] == "escalation"
        assert view["run"]["status"] == "active"


async def test_orchestration_task_api_deps_gate_and_run_completion(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """P0 编排接口：任务依赖解锁、ready 绑定派发、门禁阻塞/首次决议生效、Run 收敛。"""
    executable = _fake_cli(tmp_path)
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(tmp_path / "cli.jsonl"))

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:claude-code"}], title="任务编排群"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        # 尚无 Run：视图为空；按任务派发 404 RUN_NOT_FOUND。
        empty = client.get(f"/sessions/{sid}/orchestration", headers=headers)
        assert empty.status_code == 200
        empty_body = empty.json()
        assert empty_body["run"] is None
        assert empty_body["tasks"] == []
        assert empty_body["gates"] == [] and empty_body["messages"] == []
        assert empty_body["stats"]["tasks_total"] == 0
        assert empty_body["stats"]["tokens"] == {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
        }
        missing_run = client.post(
            f"/sessions/{sid}/orchestration/tasks/step1/dispatch",
            json={"participant": "claude-code"},
            headers=headers,
        )
        assert missing_run.status_code == 404
        assert missing_run.json()["detail"]["code"] == "RUN_NOT_FOUND"

        step1 = client.post(
            f"/sessions/{sid}/orchestration/tasks",
            json={"task_id": "step1", "title": "第一步", "spec": "先调研"},
            headers=headers,
        )
        assert step1.status_code == 200, step1.text
        assert step1.json()["task"]["status"] == "ready"
        assert step1.json()["run"]["status"] == "active"
        step2 = client.post(
            f"/sessions/{sid}/orchestration/tasks",
            json={"task_id": "step2", "spec": "第二步", "deps": ["step1"]},
            headers=headers,
        )
        assert step2.status_code == 200 and step2.json()["task"]["status"] == "pending"
        duplicate = client.post(
            f"/sessions/{sid}/orchestration/tasks",
            json={"task_id": "step1", "spec": "重复 id"},
            headers=headers,
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["detail"]["code"] == "TASK_EXISTS"

        # 依赖未完成：dispatch pending 任务 409 TASK_NOT_READY。
        blocked_dispatch = client.post(
            f"/sessions/{sid}/orchestration/tasks/step2/dispatch",
            json={"participant": "claude-code", "prompt": "REPORT_OK 第二步"},
            headers=headers,
        )
        assert blocked_dispatch.status_code == 409
        assert blocked_dispatch.json()["detail"]["code"] == "TASK_NOT_READY"

        # 绑定已有 Task 派发 step1：收尾块成功 → step1 completed，step2 自动 ready。
        dispatched = client.post(
            f"/sessions/{sid}/orchestration/tasks/step1/dispatch",
            json={"participant": "claude-code", "prompt": "REPORT_OK 完成第一步"},
            headers=headers,
        )
        assert dispatched.status_code == 200, dispatched.text
        body = dispatched.json()
        assert body["results"][0]["status"] == "completed"
        assert body["results"][0]["report"]["outcome"] == "succeeded"
        assert body["task"]["status"] == "completed"
        tasks = {item["id"]: item for item in body["orchestration"]["tasks"]}
        assert tasks["step1"]["dispatches"][0]["status"] == "completed"
        assert tasks["step2"]["status"] == "ready"
        assert body["orchestration"]["run"]["status"] == "active"

        # 决策门禁：blocked 任务不能派发；第一次决议生效、同答案幂等、不同答案 409。
        gate = client.post(
            f"/sessions/{sid}/orchestration/tasks/step2/gate",
            json={"question": "是否继续第二步？", "options": ["继续", "停止"]},
            headers=headers,
        )
        assert gate.status_code == 200, gate.text
        gate_id = gate.json()["gate"]["id"]
        assert gate.json()["gate"]["status"] == "pending"
        assert gate.json()["task"]["status"] == "blocked"
        busy_dispatch = client.post(
            f"/sessions/{sid}/orchestration/tasks/step2/dispatch",
            json={"participant": "claude-code", "prompt": "REPORT_OK 第二步"},
            headers=headers,
        )
        assert busy_dispatch.status_code == 409
        assert busy_dispatch.json()["detail"]["code"] == "TASK_NOT_READY"
        resolved = client.post(
            f"/sessions/{sid}/orchestration/gates/{gate_id}/resolve",
            json={"resolution": "继续"},
            headers=headers,
        )
        assert resolved.status_code == 200, resolved.text
        assert resolved.json()["gate"]["status"] == "resolved"
        assert resolved.json()["task"]["status"] == "ready"
        again = client.post(
            f"/sessions/{sid}/orchestration/gates/{gate_id}/resolve",
            json={"resolution": "继续"},
            headers=headers,
        )
        assert again.status_code == 200
        conflict = client.post(
            f"/sessions/{sid}/orchestration/gates/{gate_id}/resolve",
            json={"resolution": "停止"},
            headers=headers,
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "ANSWER_CONFLICT"
        unknown_gate = client.post(
            f"/sessions/{sid}/orchestration/gates/gate_missing/resolve",
            json={"resolution": "x"},
            headers=headers,
        )
        assert unknown_gate.status_code == 404
        assert unknown_gate.json()["detail"]["code"] == "GATE_NOT_FOUND"

        # 派发 step2 → 两个任务都完成，Run 收敛为 completed。
        second = client.post(
            f"/sessions/{sid}/orchestration/tasks/step2/dispatch",
            json={"participant": "claude-code", "prompt": "REPORT_OK 完成第二步"},
            headers=headers,
        )
        assert second.status_code == 200, second.text
        assert second.json()["task"]["status"] == "completed"
        view = client.get(f"/sessions/{sid}/orchestration", headers=headers).json()
        assert view["run"]["status"] == "completed" and view["run"]["finished_at"]
        assert [t["status"] for t in view["tasks"]] == ["completed", "completed"]
        assert view["gates"][0]["resolution"] == "继续"


async def test_orchestration_message_api_validation_and_inbox(tmp_path: Path) -> None:
    """P3-12 消息接口：只落收件箱事实（自动建 Run / 默认收件人），校验主题与类型，非群聊拒绝。"""
    executable = _fake_cli(tmp_path)
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        plain = client.post(
            "/sessions", json={"title": "普通", "personal": True}, headers=headers
        ).json()["session_id"]
        not_group = client.post(
            f"/sessions/{plain}/orchestration/messages",
            json={"subject": "开工"},
            headers=headers,
        )
        assert not_group.status_code == 400
        assert not_group.json()["detail"]["code"] == "NOT_GROUP_SESSION"

        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:claude-code"}], title="编排群"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        # 错误管理令牌一律 403（测试形态未注入 control_token 时，无头回环请求按可信来源放行）。
        bad_token = client.post(
            f"/sessions/{sid}/orchestration/messages",
            json={"subject": "开工"},
            headers={"x-ua-control-token": "wrong-token"},
        )
        assert bad_token.status_code == 403

        # 参数校验失败不落库、不建 Run。
        blank = client.post(
            f"/sessions/{sid}/orchestration/messages", json={"subject": ""}, headers=headers
        )
        assert blank.status_code == 422
        bad_type = client.post(
            f"/sessions/{sid}/orchestration/messages",
            json={"subject": "x", "type": "bogus"},
            headers=headers,
        )
        assert bad_type.status_code == 422
        assert client.get(f"/sessions/{sid}/orchestration", headers=headers).json()["run"] is None

        # 首条消息自动建 Run；留空收件人=整个运行，默认发件人 user。
        first = client.post(
            f"/sessions/{sid}/orchestration/messages",
            json={"subject": "开工", "body": "先读代码"},
            headers=headers,
        )
        assert first.status_code == 200, first.text
        message = first.json()["message"]
        run = first.json()["orchestration"]["run"]
        assert message["subject"] == "开工" and message["type"] == "status"
        assert message["to"] == f"run:{run['id']}" and message["from"] == "user"
        assert run["objective"] == "开工"
        assert first.json()["orchestration"]["stats"]["tasks_total"] == 0

        # 第二条显式收件人/类型/发件人：仍在同一个 Run，不重复建 Run。
        second = client.post(
            f"/sessions/{sid}/orchestration/messages",
            json={
                "subject": "继续？",
                "to": "cli:claude-code",
                "type": "question",
                "sender": "coordinator",
            },
            headers=headers,
        )
        assert second.status_code == 200, second.text
        assert second.json()["message"]["to"] == "cli:claude-code"
        assert second.json()["message"]["from"] == "coordinator"
        assert second.json()["orchestration"]["run"]["id"] == run["id"]
        view = client.get(f"/sessions/{sid}/orchestration", headers=headers).json()
        assert [item["subject"] for item in view["messages"]] == ["开工", "继续？"]


async def test_group_write_task_orchestration_mapping(tmp_path: Path, monkeypatch: Any) -> None:
    """P0 统一映射：写任务 claim=Task ready、写回合 Dispatch 带 worktree、merge/reject 定稿。"""
    executable = _fake_cli(tmp_path)
    repo = _make_repo(tmp_path / "repo")
    data_dir = tmp_path / ".ua"
    app = await _build_app(
        tmp_path,
        [_card("claude-code", "Claude Code", executable)],
        workspace=repo,
        data_dir=data_dir,
    )
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(tmp_path / "cli.jsonl"))

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:claude-code"}], title="写任务编排群"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        claimed = client.post(
            f"/sessions/{sid}/group/tasks/t1/claim",
            json={"participant": "claude-code", "title": "更新说明"},
            headers=headers,
        )
        assert claimed.status_code == 200, claimed.text
        worktree = claimed.json()["task"]["worktree"]
        view = client.get(f"/sessions/{sid}", headers=headers).json()["orchestration"]
        assert view["run"]["status"] == "active"
        assert len(view["tasks"]) == 1
        task = view["tasks"][0]
        assert task["id"] == "t1" and task["title"] == "更新说明"
        assert task["status"] == "ready" and task["dispatches"] == []

        # 写回合未汇报：Dispatch 带 worktree、failed/unreported；Task 回 ready 计失败。
        first = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code 更新 README", "mode": "write"},
            headers=headers,
        )
        assert first.status_code == 200, first.text
        view = client.get(f"/sessions/{sid}", headers=headers).json()["orchestration"]
        task = view["tasks"][0]
        assert task["status"] == "ready" and task["failure_count"] == 1
        dispatch = task["dispatches"][0]
        assert dispatch["participant"] == "cli:claude-code" and dispatch["mode"] == "write"
        assert dispatch["worktree"] == worktree
        assert dispatch["status"] == "failed" and dispatch["last_failure"] == "unreported"

        # 写回合回报成功：Dispatch completed、Task 仍 ready（等评审），不提前定稿。
        second = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code REPORT_OK 再改一遍 README", "mode": "write"},
            headers=headers,
        )
        assert second.status_code == 200, second.text
        view = client.get(f"/sessions/{sid}", headers=headers).json()["orchestration"]
        task = view["tasks"][0]
        assert task["status"] == "ready" and task["result"] == "已完成评审"
        assert task["completed_at"] is None
        assert len(task["dispatches"]) == 2
        first_dispatch, second_dispatch = task["dispatches"]
        assert second_dispatch["status"] == "completed" and second_dispatch["attempt"] == 2
        assert second_dispatch["retry_of"] == first_dispatch["id"]
        assert second_dispatch["worktree"] == worktree

        # 提交：编排层不改结论（仍等评审）。
        submitted = client.post(
            f"/sessions/{sid}/group/tasks/t1/submit",
            json={"summary": "按说明修改"},
            headers=headers,
        )
        assert submitted.status_code == 200, submitted.text
        view = client.get(f"/sessions/{sid}", headers=headers).json()["orchestration"]
        assert view["tasks"][0]["status"] == "ready"

        # 合并 = 评审通过 → Task completed，Run completed。
        merged = client.post(
            f"/sessions/{sid}/group/tasks/t1/merge",
            json={"note": "可以"},
            headers=headers,
        )
        assert merged.status_code == 200, merged.text
        view = client.get(f"/sessions/{sid}", headers=headers).json()["orchestration"]
        assert view["tasks"][0]["status"] == "completed"
        assert view["tasks"][0]["result"] == "可以"
        assert view["run"]["status"] == "completed"
        assert any(m["subject"] == "review: merged" for m in view["messages"])

        # 拒绝 = 评审不通过 → Task failed，并留下评审邮件。
        claimed2 = client.post(
            f"/sessions/{sid}/group/tasks/t2/claim",
            json={"participant": "claude-code", "title": "另一个改动"},
            headers=headers,
        )
        assert claimed2.status_code == 200, claimed2.text
        rejected = client.post(
            f"/sessions/{sid}/group/tasks/t2/reject",
            json={"note": "不采纳"},
            headers=headers,
        )
        assert rejected.status_code == 200, rejected.text
        view = client.get(f"/sessions/{sid}", headers=headers).json()["orchestration"]
        by_id = {item["id"]: item for item in view["tasks"]}
        assert by_id["t1"]["status"] == "completed"
        assert by_id["t2"]["status"] == "failed" and by_id["t2"]["result"] == "不采纳"
        assert any(m["subject"] == "review: rejected" for m in view["messages"])


async def test_orchestration_startup_reconcile_lost(tmp_path: Path) -> None:
    """重启对账：启动 lifespan 时把上次进程遗留的 dispatched 尝试结算为 lost。"""
    executable = _fake_cli(tmp_path)
    data_dir = tmp_path / ".ua"
    store = OrchestrationStore(data_dir)
    try:
        run = store.ensure_run("sess-reconcile", objective="重启对账")
        store.create_task(run["id"], "残留任务", task_id="stale1")
        stale = store.start_dispatch(
            run["id"],
            "stale1",
            session_id="sess-reconcile",
            participant="cli:claude-code",
            mode="readonly",
        )
        assert stale["status"] == "dispatched"
    finally:
        store.close()

    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    with TestClient(app, client=("127.0.0.1", 50000)):
        pass

    reopened = OrchestrationStore(data_dir)
    try:
        dispatch = reopened.get_dispatch(stale["id"])
        assert dispatch is not None
        assert dispatch["status"] == "failed" and dispatch["last_failure"] == "lost"
        assert dispatch["settled_at"]
        task = reopened.get_task("stale1")
        assert task is not None
        assert task["status"] == "ready" and task["failure_count"] == 1
        messages = reopened.list_messages(run["id"])
        assert [m["type"] for m in messages] == ["dispatch", "status"]
        assert messages[-1]["subject"] == "status: lost"
    finally:
        reopened.close()


async def _wait_orchestration(
    client: Any,
    session_id: str,
    headers: dict[str, str],
    predicate: Any,
    *,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    last: dict[str, Any] | None = None
    while loop.time() < deadline:
        response = client.get(f"/sessions/{session_id}/orchestration", headers=headers)
        assert response.status_code == 200, response.text
        last = response.json()
        if predicate(last):
            return last
        await asyncio.sleep(0.05)
    raise AssertionError(f"等待编排状态超时：{last}")


async def test_orchestration_supervisor_auto_dispatch_and_retry(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """P1 监督器：带 assignee 的 ready 任务自动派发；失败按退避自动重试直到熔断；无 assignee 不自动派发。"""
    executable = _fake_cli(tmp_path)
    monkeypatch.setenv("UA_ORCH_SUPERVISOR_INTERVAL", "0.05")
    monkeypatch.setenv("UA_ORCH_RETRY_DELAY", "0.2")
    monkeypatch.setenv("UA_ORCH_CONCURRENCY", "2")
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(tmp_path / "cli.jsonl"))

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:claude-code"}], title="监督器群"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        # assignee 必须是本群参与者。
        bad = client.post(
            f"/sessions/{sid}/orchestration/tasks",
            json={"task_id": "bad", "spec": "x", "assignee": "nobody"},
            headers=headers,
        )
        assert bad.status_code == 400
        assert bad.json()["detail"]["code"] == "UNKNOWN_PARTICIPANT"

        manual = client.post(
            f"/sessions/{sid}/orchestration/tasks",
            json={"task_id": "manual", "spec": "REPORT_OK 手动任务"},
            headers=headers,
        )
        assert manual.status_code == 200
        assert manual.json()["task"]["assignee"] is None

        auto1 = client.post(
            f"/sessions/{sid}/orchestration/tasks",
            json={"task_id": "auto1", "spec": "REPORT_OK 自动一", "assignee": "claude-code"},
            headers=headers,
        )
        assert auto1.status_code == 200, auto1.text
        assert auto1.json()["task"]["assignee"] == "cli:claude-code"
        chained = client.post(
            f"/sessions/{sid}/orchestration/tasks",
            json={
                "task_id": "auto2",
                "spec": "REPORT_OK 自动二",
                "assignee": "claude-code",
                "deps": ["auto1"],
            },
            headers=headers,
        )
        assert chained.status_code == 200 and chained.json()["task"]["status"] == "pending"

        # 未交收尾块的任务：每轮都按 unreported 失败，退避后自动重试，达上限熔断为 failed。
        flaky = client.post(
            f"/sessions/{sid}/orchestration/tasks",
            json={"task_id": "flaky", "spec": "这轮不交收尾块", "assignee": "claude-code"},
            headers=headers,
        )
        assert flaky.status_code == 200

        def all_settled(view: dict[str, Any]) -> bool:
            tasks = {item["id"]: item for item in view["tasks"]}
            return (
                tasks["auto1"]["status"] == "completed"
                and tasks["auto2"]["status"] == "completed"
                and tasks["flaky"]["status"] == "failed"
                and tasks["flaky"]["failure_count"] == 3
            )

        view = await _wait_orchestration(client, sid, headers, all_settled)
        tasks = {item["id"]: item for item in view["tasks"]}

        # 自动派发绑定了原任务，只读回合，收尾块结论落回任务。
        assert len(tasks["auto1"]["dispatches"]) == 1
        first = tasks["auto1"]["dispatches"][0]
        assert first["participant"] == "cli:claude-code" and first["mode"] == "readonly"
        assert first["status"] == "completed" and first["outcome"] == "succeeded"
        assert tasks["auto1"]["result"] == "已完成评审"
        # 依赖完成后自动就绪并被监督器继续派发（无需人工触发）。
        assert len(tasks["auto2"]["dispatches"]) == 1
        assert tasks["auto2"]["dispatches"][0]["status"] == "completed"

        # 三轮失败自动重试：attempt 递增、retry_of 串起上一次失败，最终熔断。
        flaky_dispatches = tasks["flaky"]["dispatches"]
        assert [item["attempt"] for item in flaky_dispatches] == [1, 2, 3]
        assert all(item["last_failure"] == "unreported" for item in flaky_dispatches)
        assert flaky_dispatches[0]["retry_of"] is None
        assert flaky_dispatches[1]["retry_of"] == flaky_dispatches[0]["id"]
        assert flaky_dispatches[2]["retry_of"] == flaky_dispatches[1]["id"]
        assert tasks["flaky"]["result"]

        # 没有 assignee 的任务不会被监督器碰：仍是 ready、没有任何派发。
        assert tasks["manual"]["status"] == "ready"
        assert tasks["manual"]["dispatches"] == []

        # 带 assignee 的任务已全部收尾；只有未指定的 manual 仍是 ready，Run 保持 active。
        assert view["run"]["status"] == "active"
        assert all(
            item["participant"] != "cli:claude-code" or item["task_id"] != "manual"
            for item in [d for task in view["tasks"] for d in task["dispatches"]]
        )

        # worker 侧：子进程拿到数据目录（用于 `ua orchestration report` 发现后端），
        # 提示词带上报通道与本次派发 id。
        entries = _jsonl(tmp_path / "cli.jsonl")
        assert entries
        assert all(entry["data_dir_env"] == str(tmp_path / ".ua") for entry in entries)
        assert any(
            "【上报通道】" in entry["prompt"]
            and "ua orchestration report --dispatch dsp_" in entry["prompt"]
            for entry in entries
        )


async def test_orchestration_report_endpoint_via_token(tmp_path: Path) -> None:
    """P1-B 上报端点：令牌鉴权、outcome 校验、结算在途派发、重复上报 409。"""
    executable = _fake_cli(tmp_path)
    data_dir = tmp_path / ".ua"
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        store = OrchestrationStore(data_dir)
        try:
            token = store.report_token()
            run = store.ensure_run("sess-report", objective="上报通道测试")
            store.create_task(run["id"], "写方案", task_id="write1")
            write_dispatch = store.start_dispatch(
                run["id"],
                "write1",
                session_id="sess-report",
                participant="cli:claude-code",
                mode="write",
            )
            store.create_task(run["id"], "做调研", task_id="read1")
            read_dispatch = store.start_dispatch(
                run["id"],
                "read1",
                session_id="sess-report",
                participant="cli:claude-code",
                mode="readonly",
            )
        finally:
            store.close()

        def post(dispatch_id: str, body: dict[str, Any], token_value: str | None) -> Any:
            headers = {"x-ua-orch-token": token_value} if token_value is not None else {}
            return client.post(
                f"/internal/orchestration/dispatches/{dispatch_id}/report",
                json=body,
                headers=headers,
            )

        # 无令牌 / 错令牌 → 403 ORCH_TOKEN_INVALID（不依赖管理面 cookie）。
        for bad_token in (None, "", "wrong-token"):
            denied = post(write_dispatch["id"], {"outcome": "succeeded"}, bad_token)
            assert denied.status_code == 403, denied.text
            assert denied.json()["detail"]["code"] == "ORCH_TOKEN_INVALID"

        # 令牌正确但 outcome 非法 → 400 INVALID_OUTCOME。
        invalid = post(write_dispatch["id"], {"outcome": "done"}, token)
        assert invalid.status_code == 400
        assert invalid.json()["detail"]["code"] == "INVALID_OUTCOME"

        # 未知派发 → 404 DISPATCH_NOT_FOUND。
        missing = post("dsp_does_not_exist", {"outcome": "succeeded"}, token)
        assert missing.status_code == 404
        assert missing.json()["detail"]["code"] == "DISPATCH_NOT_FOUND"

        # 写任务经通道汇报成功：Dispatch completed、Task 回 ready 等评审（不提前定稿）。
        reported = post(
            write_dispatch["id"],
            {"outcome": "succeeded", "summary": " 写完了 ", "files": ["docs/a.md", " ", "b.txt"]},
            token,
        )
        assert reported.status_code == 200, reported.text
        payload = reported.json()
        assert payload["settled"] is True
        assert payload["dispatch"]["status"] == "completed"
        assert payload["dispatch"]["outcome"] == "succeeded"
        assert payload["dispatch"]["files_modified"] == ["docs/a.md", "b.txt"]
        assert payload["task"]["status"] == "ready"
        assert payload["task"]["result"] == "写完了"
        assert payload["task"]["completed_at"] is None

        # 同一派发重复上报 → 409（先到者生效，迟到不能改写结论）。
        duplicate = post(
            write_dispatch["id"],
            {"outcome": "failed", "summary": "推翻重来"},
            token,
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["detail"]["code"] == "DISPATCH_ALREADY_SETTLED"

        # 只读任务经通道汇报失败：Dispatch 失败、Task 累计一次失败回到 ready。
        failed = post(
            read_dispatch["id"],
            {"outcome": "failed", "summary": "资料拿不到"},
            token,
        )
        assert failed.status_code == 200, failed.text
        payload = failed.json()
        assert payload["settled"] is True
        assert payload["dispatch"]["status"] == "failed"
        assert payload["dispatch"]["outcome"] == "failed"
        assert payload["dispatch"]["last_failure"] == "worker_failed"
        assert payload["task"]["status"] == "ready"
        assert payload["task"]["failure_count"] == 1
        # 未指定 assignee 的任务不做自动退避（只有人工派发路径）。
        assert payload["task"]["retry_at"] is None


async def test_orchestration_watchdog_heartbeat_stalled_timeout_lost(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """P2 看护：事件推进心跳并入账 usage；无心跳 stalled、超时 timeout、失联 lost 分别结算。"""
    executable = _fake_cli(tmp_path)
    monkeypatch.setenv("UA_ORCH_SUPERVISOR_INTERVAL", "0.05")
    monkeypatch.setenv("UA_ORCH_RETRY_DELAY", "0.05")
    monkeypatch.setenv("UA_ORCH_STALL_SECONDS", "30")
    monkeypatch.setenv("UA_ORCH_DISPATCH_TIMEOUT", "30")
    monkeypatch.setenv("UA_ORCH_DEAD_GRACE", "0.1")
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    data_dir = tmp_path / ".ua"

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:claude-code"}], title="看护群"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        # 慢回合（首事件晚于 1s 节流窗口）：事件推进心跳，usage 落库并汇总进统计视图。
        slow = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code SLOW REPORT_OK 慢一点"},
            headers=headers,
        )
        assert slow.status_code == 200, slow.text
        view = client.get(f"/sessions/{sid}/orchestration", headers=headers).json()
        task = view["tasks"][0]
        dispatch = task["dispatches"][0]
        assert dispatch["status"] == "completed"
        assert dispatch["last_heartbeat_at"] > dispatch["created_at"]
        assert dispatch["usage"] == {
            "input_tokens": 12,
            "output_tokens": 5,
            "total_tokens": 17,
        }
        assert task["stats"]["tokens"]["total_tokens"] == 17
        assert view["stats"]["dispatches_total"] == 1
        assert view["stats"]["tokens"]["total_tokens"] == 17

        # 挂起回合：长时间没有事件心跳 → 看护按 stalled 结算并取消进程，任务回 ready 计失败。
        monkeypatch.setenv("UA_ORCH_STALL_SECONDS", "0.4")
        stalled = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code HANG 一动不动"},
            headers=headers,
        )
        assert stalled.status_code == 200, stalled.text
        view = client.get(f"/sessions/{sid}/orchestration", headers=headers).json()
        stalled_task = next(t for t in view["tasks"] if "HANG" in (t["spec"] or ""))
        stalled_dispatch = stalled_task["dispatches"][0]
        assert stalled_dispatch["status"] == "failed"
        assert stalled_dispatch["last_failure"] == "stalled"
        assert stalled_task["status"] == "ready" and stalled_task["failure_count"] == 1
        assert any(m["subject"] == "status: stalled" for m in view["messages"])

        # 超时：总时长超过看护时限（优先级高于无心跳）→ timeout 结算并取消进程。
        monkeypatch.setenv("UA_ORCH_STALL_SECONDS", "30")
        monkeypatch.setenv("UA_ORCH_DISPATCH_TIMEOUT", "0.4")
        timed = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code HANG 超时"},
            headers=headers,
        )
        assert timed.status_code == 200, timed.text
        view = client.get(f"/sessions/{sid}/orchestration", headers=headers).json()
        timed_task = next(t for t in view["tasks"] if "超时" in (t["spec"] or ""))
        timed_dispatch = timed_task["dispatches"][0]
        assert timed_dispatch["status"] == "failed"
        assert timed_dispatch["last_failure"] == "timeout"
        assert timed_task["status"] == "ready" and timed_task["failure_count"] == 1
        assert any(m["subject"] == "status: timeout" for m in view["messages"])

        # 失联：记录仍在途、但进程内已无活跃执行器，超过宽限期 → lost 结算。
        monkeypatch.setenv("UA_ORCH_DISPATCH_TIMEOUT", "30")
        store = OrchestrationStore(data_dir)
        try:
            run = store.ensure_run(sid, objective="失联测试")
            store.create_task(run["id"], "孤儿任务", task_id="orphan1")
            orphan = store.start_dispatch(
                run["id"],
                "orphan1",
                session_id=sid,
                participant="cli:claude-code",
                mode="readonly",
            )
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 10.0
            current: dict[str, Any] | None = None
            while loop.time() < deadline:
                current = store.get_dispatch(orphan["id"])
                if current is not None and current["status"] != "dispatched":
                    break
                await asyncio.sleep(0.05)
            assert current is not None and current["status"] == "failed", current
            assert current["last_failure"] == "lost"
            orphan_task = store.get_task("orphan1")
            assert orphan_task is not None and orphan_task["status"] == "ready"
            assert orphan_task["failure_count"] == 1
        finally:
            store.close()
        view = client.get(f"/sessions/{sid}/orchestration", headers=headers).json()
        assert any(m["subject"] == "status: lost" for m in view["messages"])


async def test_group_worktree_include_conflict_output_and_cleanup(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """P2 工作区补全：.worktreeinclude 复制、合并冲突预检/覆盖、任务输出回看、worktree 清理。"""
    executable = _fake_cli(tmp_path)
    repo = _make_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text(".env\nsecrets/\n", encoding="utf-8")
    (repo / ".worktreeinclude").write_text(".env\nsecrets/\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "ignore and include")
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (repo / "secrets").mkdir()
    (repo / "secrets" / "key.pem").write_text("key\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("not ignored\n", encoding="utf-8")
    data_dir = tmp_path / ".ua"
    app = await _build_app(
        tmp_path,
        [_card("claude-code", "Claude Code", executable)],
        workspace=repo,
        data_dir=data_dir,
    )
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    cli_log = tmp_path / "cli.jsonl"
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(cli_log))

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:claude-code"}], title="工作区补全"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        # 领取写任务：按 .worktreeinclude 把被忽略的本地文件带进工作树（未忽略的未跟踪文件不带）。
        claimed = client.post(
            f"/sessions/{sid}/group/tasks/t1/claim",
            json={"participant": "claude-code", "title": "改 README"},
            headers=headers,
        )
        assert claimed.status_code == 200, claimed.text
        task = claimed.json()["task"]
        worktree = Path(task["worktree"])
        branch1 = task["branch"]
        assert task["included_files"] == [".env", "secrets/key.pem"]
        assert (worktree / ".env").read_text(encoding="utf-8") == "SECRET=1\n"
        assert (worktree / "secrets" / "key.pem").is_file()
        assert not (worktree / "untracked.txt").exists()

        # 写一轮（REPORT_OK）：worker 输出子会话可回看；被忽略文件不进待审 diff。
        wrote = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={
                "prompt": "@claude-code REPORT_OK 改 README、加 note 并删掉 OLD.txt",
                "mode": "write",
            },
            headers=headers,
        )
        assert wrote.status_code == 200, wrote.text
        result = wrote.json()["results"][0]
        assert result["status"] == "completed"
        output = client.get(f"/sessions/{sid}/orchestration/tasks/t1/output", headers=headers)
        assert output.status_code == 200, output.text
        body = output.json()
        assert body["task_id"] == "t1" and body["task"]["id"] == "t1"
        assert len(body["dispatches"]) == 1
        entry = body["dispatches"][0]
        assert entry["output_available"] is True and entry["output_truncated"] is False
        assert "完成了" in entry["output"]
        assert entry["output_session"] == result["output_session"]
        missing = client.get(f"/sessions/{sid}/orchestration/tasks/t404/output", headers=headers)
        assert missing.status_code == 404

        submitted = client.post(
            f"/sessions/{sid}/group/tasks/t1/submit",
            json={"summary": "按说明修改"},
            headers=headers,
        )
        assert submitted.status_code == 200, submitted.text
        assert submitted.json()["task"]["files"] == ["OLD.txt", "README.md", "note.txt"]

        # 主仓在基线之后也改了 README：默认合并策略 abort，拒绝覆盖并返回冲突清单。
        (repo / "README.md").write_text("upstream readme\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-q", "-m", "upstream readme")
        conflict = client.post(f"/sessions/{sid}/group/tasks/t1/merge", json={}, headers=headers)
        assert conflict.status_code == 409, conflict.text
        detail = conflict.json()["detail"]
        assert detail["code"] == "MERGE_CONFLICT"
        assert detail["conflicts"] == [
            {"path": "README.md", "action": "modified", "reason": "upstream_modified"}
        ]
        assert (repo / "README.md").read_text(encoding="utf-8") == "upstream readme\n"
        assert not (repo / "note.txt").exists()
        assert (repo / "OLD.txt").is_file()
        still = client.get(f"/sessions/{sid}", headers=headers).json()["group"]["tasks"][0]
        assert still["status"] == "submitted"

        # 显式 conflict_policy=overwrite 才覆盖落盘。
        merged = client.post(
            f"/sessions/{sid}/group/tasks/t1/merge",
            json={"conflict_policy": "overwrite", "note": "确认覆盖"},
            headers=headers,
        )
        assert merged.status_code == 200, merged.text
        assert merged.json()["conflicts"] == detail["conflicts"]
        assert (repo / "README.md").read_text(encoding="utf-8") == "updated by claude\n"
        assert (repo / "note.txt").is_file()
        assert not (repo / "OLD.txt").exists()

        # 清理：只删已终结任务（merged/rejected）的 worktree，分支保留；未终结任务跳过。
        claimed2 = client.post(
            f"/sessions/{sid}/group/tasks/t2/claim",
            json={"participant": "claude-code"},
            headers=headers,
        )
        assert claimed2.status_code == 200, claimed2.text
        worktree2 = Path(claimed2.json()["task"]["worktree"])
        assert worktree2.is_dir()  # noqa: ASYNC240
        blocked = client.post(
            f"/sessions/{sid}/group/tasks/cleanup", json={"task_id": "t2"}, headers=headers
        )
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()["detail"]["code"] == "TASK_NOT_CLOSED"
        cleaned = client.post(f"/sessions/{sid}/group/tasks/cleanup", json={}, headers=headers)
        assert cleaned.status_code == 200, cleaned.text
        cbody = cleaned.json()
        assert [item["task_id"] for item in cbody["cleaned"]] == ["t1"]
        assert {"task_id": "t2", "reason": "not_closed"} in cbody["skipped"]
        assert not worktree.exists()  # noqa: ASYNC240
        assert worktree2.is_dir()  # noqa: ASYNC240
        assert branch1 in _git(repo, "branch", "--format=%(refname:short)").splitlines()
        tasks = {item["task_id"]: item for item in cbody["group"]["tasks"]}
        assert tasks["t1"]["cleaned"] is True and tasks["t1"]["cleaned_at"]
        again = client.post(f"/sessions/{sid}/group/tasks/cleanup", headers=headers)
        assert again.status_code == 200, again.text
        assert again.json()["cleaned"] == []
        reasons = {item["task_id"]: item["reason"] for item in again.json()["skipped"]}
        assert reasons == {"t1": "already_cleaned", "t2": "not_closed"}


async def test_group_review_note_feedback_and_base_drift(tmp_path: Path, monkeypatch: Any) -> None:
    """P2：驳回后可重新领取并把评审意见回灌到写派发提示词；基线漂移超阈值拒绝派发。"""
    executable = _fake_cli(tmp_path)
    repo = _make_repo(tmp_path / "repo")
    data_dir = tmp_path / ".ua"
    app = await _build_app(
        tmp_path,
        [_card("claude-code", "Claude Code", executable)],
        workspace=repo,
        data_dir=data_dir,
    )
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    cli_log = tmp_path / "cli.jsonl"
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(cli_log))

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:claude-code"}], title="回灌群"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        claimed = client.post(
            f"/sessions/{sid}/group/tasks/t1/claim",
            json={"participant": "claude-code", "title": "改 README"},
            headers=headers,
        )
        assert claimed.status_code == 200, claimed.text
        old_worktree = Path(claimed.json()["task"]["worktree"])
        wrote = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code REPORT_OK 改 README", "mode": "write"},
            headers=headers,
        )
        assert wrote.status_code == 200, wrote.text
        submitted = client.post(
            f"/sessions/{sid}/group/tasks/t1/submit",
            json={"summary": "第一版"},
            headers=headers,
        )
        assert submitted.status_code == 200, submitted.text
        rejected = client.post(
            f"/sessions/{sid}/group/tasks/t1/reject",
            json={"note": "请补测试"},
            headers=headers,
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["task"]["note"] == "请补测试"

        # 被驳回的任务允许重新领取：新 worktree、旧 worktree 自动清理、评审意见保留。
        reclaimed = client.post(
            f"/sessions/{sid}/group/tasks/t1/claim",
            json={"participant": "claude-code"},
            headers=headers,
        )
        assert reclaimed.status_code == 200, reclaimed.text
        task = reclaimed.json()["task"]
        assert task["status"] == "claimed"
        assert task["note"] == "请补测试"
        new_worktree = Path(task["worktree"])
        assert new_worktree != old_worktree
        assert new_worktree.is_dir() and not old_worktree.exists()  # noqa: ASYNC240
        orch = client.get(f"/sessions/{sid}/orchestration", headers=headers).json()
        orch_task = next(t for t in orch["tasks"] if t["id"] == "t1")
        assert orch_task["status"] == "ready"
        assert orch_task["review_note"] == "请补测试"

        # 写派发把上轮评审意见回灌进提示词。
        before = len(_jsonl(cli_log))
        again = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code REPORT_OK 按意见修改", "mode": "write"},
            headers=headers,
        )
        assert again.status_code == 200, again.text
        invocations = _jsonl(cli_log)
        assert len(invocations) == before + 1
        prompt = invocations[-1]["prompt"]
        assert "【上轮评审意见】" in prompt and "请补测试" in prompt

        # 主仓前进 3 个提交超过阈值 2：拒绝派发（不启动 worker、不写群聊记录）。
        for index in range(3):
            (repo / "upstream.txt").write_text(f"u{index}\n", encoding="utf-8")
            _git(repo, "add", "upstream.txt")
            _git(repo, "commit", "-q", "-m", f"upstream {index}")
        monkeypatch.setenv("UA_GROUP_BASE_DRIFT_LIMIT", "2")
        calls_before = len(_jsonl(cli_log))
        blocked = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code 再改一次", "mode": "write"},
            headers=headers,
        )
        assert blocked.status_code == 409, blocked.text
        drift_detail = blocked.json()["detail"]
        assert drift_detail["code"] == "BASE_DRIFT"
        assert drift_detail["task_id"] == "t1"
        assert drift_detail["behind"] == 3 and drift_detail["limit"] == 2
        assert len(drift_detail["commits"]) == 3
        assert drift_detail["commits"][0].endswith("upstream 2")
        assert len(_jsonl(cli_log)) == calls_before

        # 放宽阈值后在阈值内：派发成功，并在提示词里给出基线漂移提示。
        monkeypatch.setenv("UA_GROUP_BASE_DRIFT_LIMIT", "10")
        hinted = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code REPORT_OK 再改一次", "mode": "write"},
            headers=headers,
        )
        assert hinted.status_code == 200, hinted.text
        prompt2 = _jsonl(cli_log)[-1]["prompt"]
        assert "【基线漂移提示】" in prompt2
        assert "3 个提交" in prompt2
        assert "upstream 2" in prompt2


async def test_orchestration_worker_ask_block_and_answer_wakeup(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """ask 闭环：提问块挂起派发（waiting）+ question 邮件；答复后唤醒同一 worker 续跑并结算。"""
    executable = _fake_cli(tmp_path)
    monkeypatch.setenv("UA_ORCH_SUPERVISOR_INTERVAL", "0.05")
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(tmp_path / "cli.jsonl"))
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:claude-code"}], title="提问群"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        first = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code REPORT_OK ASK_ME 先问再做"},
            headers=headers,
        )
        assert first.status_code == 200, first.text
        outcome = first.json()["results"][0]
        assert outcome["report"] is None
        asked = outcome["question"]
        assert asked["status"] == "pending"
        assert asked["question"] == "用哪个方案？"
        assert asked["options"] == ["方案A", "方案B"]

        view = client.get(f"/sessions/{sid}/orchestration", headers=headers).json()
        task = next(item for item in view["tasks"] if "ASK_ME" in (item["spec"] or ""))
        dispatch = task["dispatches"][0]
        assert dispatch["status"] == "waiting"
        assert task["status"] == "dispatched"
        assert [q["id"] for q in view["questions"]] == [asked["id"]]
        question_mail = [m for m in view["messages"] if m["type"] == "question"]
        assert len(question_mail) == 1
        assert question_mail[0]["payload"]["question_id"] == asked["id"]
        assert len(_jsonl(tmp_path / "cli.jsonl")) == 1

        # 等待答复期间：派发不参与看护/失联结算，也不会有新的 worker 回合。
        await asyncio.sleep(0.3)
        assert len(_jsonl(tmp_path / "cli.jsonl")) == 1

        # 管理员答复：立即安排唤醒同一 worker（同一派发/参与者子会话）续跑。
        answered = client.post(
            f"/sessions/{sid}/orchestration/questions/{asked['id']}/answer",
            json={"answer": "方案A"},
            headers=headers,
        )
        assert answered.status_code == 200, answered.text
        assert answered.json()["question"]["status"] == "answered"
        assert answered.json()["question"]["answer"] == "方案A"

        def completed_later(payload: dict[str, Any]) -> bool:
            tasks = {item["id"]: item for item in payload["tasks"]}
            target = tasks.get(task["id"])
            return target is not None and target["status"] == "completed"

        final = await _wait_orchestration(client, sid, headers, completed_later)
        final_task = next(item for item in final["tasks"] if item["id"] == task["id"])
        assert len(final_task["dispatches"]) == 1
        final_dispatch = final_task["dispatches"][0]
        assert final_dispatch["id"] == dispatch["id"]
        assert final_dispatch["attempt"] == 1
        assert final_dispatch["status"] == "completed"
        assert final_dispatch["outcome"] == "succeeded"
        assert final_task["result"] == "已完成评审"
        assert final["questions"][0]["status"] == "answered"
        assert any(
            m["type"] == "status" and m["to"] == "cli:claude-code" and "方案A" in m["body"]
            for m in final["messages"]
        )
        assert any(m["subject"] == "worker_done: succeeded" for m in final["messages"])

        # 第二轮由同一参与者子会话续跑（Claude 带 --resume），提示词注入问题与答复。
        invocations = _jsonl(tmp_path / "cli.jsonl")
        assert len(invocations) == 2
        assert "--resume" not in invocations[0]["args"]
        assert "--resume" in invocations[1]["args"]
        resume_prompt = invocations[1]["prompt"]
        assert "【提问已获答复】" in resume_prompt
        assert "用哪个方案？" in resume_prompt and "方案A" in resume_prompt

        # 群聊记录里只落可见文本，不出现提问块标记。
        detail = client.get(f"/sessions/{sid}", headers=headers)
        assert detail.status_code == 200, detail.text
        assert all(
            "===WORKER_QUESTION===" not in json.dumps(e, ensure_ascii=False)
            for e in detail.json().get("events", [])
        )


async def test_orchestration_question_routes_via_token_and_admin(tmp_path: Path) -> None:
    """worker 提问通道（内部令牌）与管理员答复路由：鉴权、幂等/冲突、作废与未知。"""
    executable = _fake_cli(tmp_path)
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    data_dir = tmp_path / ".ua"
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:claude-code"}], title="提问通道群"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]
        store = OrchestrationStore(data_dir)
        try:
            token = store.report_token()
            run = store.ensure_run(sid, objective="提问通道")
            store.create_task(run["id"], "REPORT_OK 通道提问任务", task_id="chan1")
            dispatch = store.start_dispatch(
                run["id"],
                "chan1",
                session_id=sid,
                participant="cli:claude-code",
                mode="readonly",
            )
            store.create_task(run["id"], "已结束任务", task_id="chan2")
            done_dispatch = store.start_dispatch(
                run["id"],
                "chan2",
                session_id=sid,
                participant="cli:claude-code",
                mode="readonly",
            )
            store.settle_dispatch(
                done_dispatch["id"],
                report=WorkerReport(outcome="succeeded", summary="早就做完了"),
                turn_status="completed",
            )
        finally:
            store.close()

        # 内部提问通道：令牌鉴权（不依赖管理面 cookie）。
        for bad_token in (None, "", "wrong-token"):
            denied = client.post(
                f"/internal/orchestration/dispatches/{dispatch['id']}/ask",
                json={"question": "x"},
                headers={"x-ua-orch-token": bad_token} if bad_token is not None else {},
            )
            assert denied.status_code == 403, denied.text
            assert denied.json()["detail"]["code"] == "ORCH_TOKEN_INVALID"

        token_headers = {"x-ua-orch-token": token}
        asked_resp = client.post(
            f"/internal/orchestration/dispatches/{dispatch['id']}/ask",
            json={"question": "选哪条路？", "options": ["a", " b ", "a", ""]},
            headers=token_headers,
        )
        assert asked_resp.status_code == 200, asked_resp.text
        asked = asked_resp.json()["question"]
        assert asked["status"] == "pending"
        assert asked["question"] == "选哪条路？" and asked["options"] == ["a", "b"]

        # 已完成派发不能再提问。
        closed = client.post(
            f"/internal/orchestration/dispatches/{done_dispatch['id']}/ask",
            json={"question": "还能问吗"},
            headers=token_headers,
        )
        assert closed.status_code == 409
        assert closed.json()["detail"]["code"] == "DISPATCH_NOT_ACTIVE"

        # 轮询答复通道：令牌 + 未知提问 404。
        polled = client.get(
            f"/internal/orchestration/questions/{asked['id']}", headers=token_headers
        )
        assert polled.status_code == 200 and polled.json()["question"]["status"] == "pending"
        assert client.get(f"/internal/orchestration/questions/{asked['id']}").status_code == 403
        missing_question = client.get(
            "/internal/orchestration/questions/q_missing", headers=token_headers
        )
        assert missing_question.status_code == 404
        assert missing_question.json()["detail"]["code"] == "QUESTION_NOT_FOUND"

        # 管理员列表路由：按状态过滤。
        listed = client.get(
            f"/sessions/{sid}/orchestration/questions?status=pending", headers=headers
        )
        assert listed.status_code == 200, listed.text
        assert [q["id"] for q in listed.json()["questions"]] == [asked["id"]]
        none_answered = client.get(
            f"/sessions/{sid}/orchestration/questions?status=answered", headers=headers
        )
        assert none_answered.json()["questions"] == []

        # 答复：未知提问 404；空答复 422；第一次答复生效。
        unknown = client.post(
            f"/sessions/{sid}/orchestration/questions/q_missing/answer",
            json={"answer": "x"},
            headers=headers,
        )
        assert unknown.status_code == 404
        assert unknown.json()["detail"]["code"] == "QUESTION_NOT_FOUND"
        blank = client.post(
            f"/sessions/{sid}/orchestration/questions/{asked['id']}/answer",
            json={"answer": ""},
            headers=headers,
        )
        assert blank.status_code == 422
        answered = client.post(
            f"/sessions/{sid}/orchestration/questions/{asked['id']}/answer",
            json={"answer": "走 a", "answered_by": "coordinator"},
            headers=headers,
        )
        assert answered.status_code == 200, answered.text
        answer_payload = answered.json()
        assert answer_payload["question"]["status"] == "answered"
        assert answer_payload["question"]["answer"] == "走 a"
        assert answer_payload["question"]["answered_by"] == "coordinator"

        # 同答案重复提交幂等；不同答案 409 ANSWER_CONFLICT。
        repeated = client.post(
            f"/sessions/{sid}/orchestration/questions/{asked['id']}/answer",
            json={"answer": "走 a"},
            headers=headers,
        )
        assert repeated.status_code == 200
        assert (
            repeated.json()["question"]["answered_at"] == answer_payload["question"]["answered_at"]
        )
        conflict = client.post(
            f"/sessions/{sid}/orchestration/questions/{asked['id']}/answer",
            json={"answer": "走 b"},
            headers=headers,
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "ANSWER_CONFLICT"

        # 内部轮询读到答复内容。
        final_poll = client.get(
            f"/internal/orchestration/questions/{asked['id']}", headers=token_headers
        )
        assert final_poll.status_code == 200
        assert final_poll.json()["question"]["status"] == "answered"
        assert final_poll.json()["question"]["answer"] == "走 a"

        # 派发已结算后再答复未决提问：提问随结算作废 409 QUESTION_EXPIRED。
        store = OrchestrationStore(data_dir)
        try:
            store.create_task(run["id"], "待结算任务", task_id="chan3")
            third = store.start_dispatch(
                run["id"],
                "chan3",
                session_id=sid,
                participant="cli:claude-code",
                mode="readonly",
            )
            late_question = store.ask_question(third["id"], "来不及答了")
            store.settle_dispatch(
                third["id"],
                report=WorkerReport(outcome="succeeded", summary="做完了"),
                turn_status="completed",
            )
        finally:
            store.close()
        expired = client.post(
            f"/sessions/{sid}/orchestration/questions/{late_question['id']}/answer",
            json={"answer": "晚了"},
            headers=headers,
        )
        assert expired.status_code == 409
        assert expired.json()["detail"]["code"] == "QUESTION_EXPIRED"


async def test_orchestration_message_delivery_admin_and_worker_channels(tmp_path: Path) -> None:
    """消息投递语义（#23）：管理员/worker 通道的地址解析、收件箱逐读者已读、ack 与线程。"""
    executable = _fake_cli(tmp_path)
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    data_dir = tmp_path / ".ua"
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:claude-code"}], title="消息语义群"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]
        store = OrchestrationStore(data_dir)
        try:
            token = store.report_token()
            run = store.ensure_run(sid, objective="消息语义")
            store.create_task(run["id"], "在途任务", task_id="msg1")
            active = store.start_dispatch(
                run["id"], "msg1", session_id=sid, participant="cli:claude-code", mode="readonly"
            )
            store.create_task(run["id"], "已结束任务", task_id="msg2")
            done = store.start_dispatch(
                run["id"], "msg2", session_id=sid, participant="cli:claude-code", mode="readonly"
            )
            store.settle_dispatch(
                done["id"],
                report=WorkerReport(outcome="succeeded", summary="做完了"),
                turn_status="completed",
            )
        finally:
            store.close()

        msgs_url = f"/sessions/{sid}/orchestration/messages"

        # —— 管理员发送：地址解析与校验矩阵 ——
        bad_participant = client.post(
            msgs_url, json={"subject": "x", "to": "nobody"}, headers=headers
        )
        assert bad_participant.status_code == 400
        assert bad_participant.json()["detail"]["code"] == "INVALID_ADDRESS"
        for raw_to in ("run:", "dispatch:"):
            bad_short = client.post(msgs_url, json={"subject": "x", "to": raw_to}, headers=headers)
            assert bad_short.status_code == 400, raw_to
            assert bad_short.json()["detail"]["code"] == "INVALID_ADDRESS"
        unknown_run = client.post(
            msgs_url, json={"subject": "x", "to": "run:run_missing"}, headers=headers
        )
        assert unknown_run.status_code == 404
        assert unknown_run.json()["detail"]["code"] == "RUN_NOT_FOUND"
        unknown_dispatch = client.post(
            msgs_url, json={"subject": "x", "to": "dispatch:dsp_missing"}, headers=headers
        )
        assert unknown_dispatch.status_code == 404
        assert unknown_dispatch.json()["detail"]["code"] == "DISPATCH_NOT_FOUND"
        closed_dispatch = client.post(
            msgs_url,
            json={"subject": "x", "to": f"dispatch:{done['id']}"},
            headers=headers,
        )
        assert closed_dispatch.status_code == 409
        assert closed_dispatch.json()["detail"]["code"] == "DISPATCH_NOT_ACTIVE"
        for group_to in ("@all", ""):
            worker_done = client.post(
                msgs_url,
                json={"subject": "x", "type": "worker_done", "to": group_to},
                headers=headers,
            )
            assert worker_done.status_code == 400, group_to
            assert worker_done.json()["detail"]["code"] == "INVALID_ADDRESS"
        bad_reply = client.post(
            msgs_url,
            json={"subject": "x", "to": "user", "reply_to": "msg_missing"},
            headers=headers,
        )
        assert bad_reply.status_code == 404
        assert bad_reply.json()["detail"]["code"] == "MESSAGE_NOT_FOUND"

        default_sent = client.post(
            msgs_url, json={"subject": "默认广播", "body": "看齐"}, headers=headers
        )
        assert default_sent.status_code == 200, default_sent.text
        default_body = default_sent.json()
        default_msg = default_body["message"]
        assert default_msg["to"] == f"run:{run['id']}"
        assert default_msg["from"] == "user" and default_msg["type"] == "status"
        assert not default_msg["read"]
        assert default_body["deliveries"] == []

        dispatch_sent = client.post(
            msgs_url,
            json={
                "subject": "补充要求",
                "body": "先写测试",
                "to": f"dispatch:{active['id']}",
            },
            headers=headers,
        )
        assert dispatch_sent.status_code == 200, dispatch_sent.text
        dispatch_body = dispatch_sent.json()
        sent_msg = dispatch_body["message"]
        assert sent_msg["to"] == f"dispatch:{active['id']}"
        assert dispatch_body["deliveries"] == [
            {
                "dispatch_id": active["id"],
                "participant": "cli:claude-code",
                "dispatch_status": "dispatched",
                "pending_question": None,
                "wake_requested": False,
            }
        ]

        all_sent = client.post(
            msgs_url,
            json={"subject": "全体通知", "body": "注意时间", "to": "@all"},
            headers=headers,
        )
        assert all_sent.status_code == 200, all_sent.text
        all_msg = all_sent.json()["message"]
        assert all_msg["to"] == "@all"
        coord_sent = client.post(
            msgs_url,
            json={"subject": "给协调者", "to": "user", "sender": "reviewer"},
            headers=headers,
        )
        assert coord_sent.status_code == 200, coord_sent.text
        coord_msg = coord_sent.json()["message"]
        assert coord_msg["to"] == "user" and coord_msg["from"] == "reviewer"
        ref_sent = client.post(
            msgs_url, json={"subject": "给参与者", "to": "@claude-code"}, headers=headers
        )
        assert ref_sent.status_code == 200, ref_sent.text
        ref_msg = ref_sent.json()["message"]
        assert ref_msg["to"] == "cli:claude-code"

        # —— 管理员收件箱：按读者隔离，peek 不消费 ——
        inbox_url = f"/sessions/{sid}/orchestration/inbox"
        dispatch_peek = client.get(
            inbox_url,
            params={"reader": f"dispatch:{active['id']}", "peek": "true"},
            headers=headers,
        )
        assert dispatch_peek.status_code == 200, dispatch_peek.text
        dispatch_peek_body = dispatch_peek.json()
        assert dispatch_peek_body["reader"] == f"dispatch:{active['id']}"
        dispatch_ids = [m["id"] for m in dispatch_peek_body["messages"]]
        for expected_id in (sent_msg["id"], default_msg["id"], all_msg["id"], ref_msg["id"]):
            assert expected_id in dispatch_ids
        assert coord_msg["id"] not in dispatch_ids
        # 自己发的消息不回显：协调者广播不会进协调者收件箱；worker 收尾邮件进。
        user_peek = client.get(
            inbox_url, params={"reader": "user", "peek": "true"}, headers=headers
        )
        assert user_peek.status_code == 200, user_peek.text
        assert user_peek.json()["reader"] == "user"
        user_messages = user_peek.json()["messages"]
        assert coord_msg["id"] in [m["id"] for m in user_messages]
        assert {m["subject"] for m in user_messages} == {"worker_done: succeeded", "给协调者"}
        no_dispatch_reader = client.get(
            inbox_url, params={"reader": "dispatch:dsp_missing", "peek": "true"}, headers=headers
        )
        assert no_dispatch_reader.status_code == 404
        assert no_dispatch_reader.json()["detail"]["code"] == "DISPATCH_NOT_FOUND"
        unknown_reader = client.get(
            inbox_url, params={"reader": "nobody", "peek": "true"}, headers=headers
        )
        assert unknown_reader.status_code == 400
        assert unknown_reader.json()["detail"]["code"] == "UNKNOWN_PARTICIPANT"

        # —— worker 内部通道：令牌鉴权 ——
        token_headers = {"x-ua-orch-token": token}
        inbox_internal = f"/internal/orchestration/dispatches/{active['id']}/inbox"
        ack_internal = f"/internal/orchestration/messages/{sent_msg['id']}/ack"
        send_internal = f"/internal/orchestration/dispatches/{active['id']}/messages"
        for bad_token in (None, "", "wrong-token"):
            bad_headers = {"x-ua-orch-token": bad_token} if bad_token is not None else {}
            for method, url, body in (
                ("get", inbox_internal, None),
                ("post", ack_internal, {"dispatch_id": active["id"]}),
                ("post", send_internal, {"subject": "x"}),
            ):
                resp = getattr(client, method)(
                    url, headers=bad_headers, **({"json": body} if body is not None else {})
                )
                assert resp.status_code == 403, f"{method} {url}: {resp.text}"
                assert resp.json()["detail"]["code"] == "ORCH_TOKEN_INVALID"

        worker_peek = client.get(inbox_internal, params={"peek": "true"}, headers=token_headers)
        assert worker_peek.status_code == 200, worker_peek.text
        worker_peek_body = worker_peek.json()
        assert worker_peek_body["dispatch_id"] == active["id"]
        assert worker_peek_body["reader"] == f"dispatch:{active['id']}"
        worker_ids = [m["id"] for m in worker_peek_body["messages"]]
        assert worker_peek_body["count"] == len(worker_ids)
        for expected_id in (sent_msg["id"], default_msg["id"], all_msg["id"]):
            assert expected_id in worker_ids
        assert coord_msg["id"] not in worker_ids
        worker_take = client.get(inbox_internal, headers=token_headers)
        assert worker_take.status_code == 200
        assert [m["id"] for m in worker_take.json()["messages"]] == worker_ids
        worker_again = client.get(inbox_internal, headers=token_headers)
        assert worker_again.status_code == 200 and worker_again.json()["messages"] == []
        unknown_dispatch_inbox = client.get(
            "/internal/orchestration/dispatches/dsp_missing/inbox", headers=token_headers
        )
        assert unknown_dispatch_inbox.status_code == 404
        assert unknown_dispatch_inbox.json()["detail"]["code"] == "DISPATCH_NOT_FOUND"

        # worker 按派发身份 ack：幂等、逐读者回执；不在该派发收件箱的消息 404。
        acked = client.post(
            f"/internal/orchestration/messages/{sent_msg['id']}/ack",
            json={"dispatch_id": active["id"]},
            headers=token_headers,
        )
        assert acked.status_code == 200, acked.text
        acked_body = acked.json()
        assert acked_body["reader"] == f"dispatch:{active['id']}"
        assert acked_body["message"]["read"]
        receipt = next(
            r for r in acked_body["receipts"] if r["reader"] == f"dispatch:{active['id']}"
        )
        assert receipt["acked_at"] is not None and receipt["read_at"] is not None
        acked_again = client.post(
            f"/internal/orchestration/messages/{sent_msg['id']}/ack",
            json={"dispatch_id": active["id"]},
            headers=token_headers,
        )
        assert acked_again.status_code == 200
        assert acked_again.json()["receipts"] == acked_body["receipts"]
        unknown_msg_ack = client.post(
            "/internal/orchestration/messages/msg_missing/ack",
            json={"dispatch_id": active["id"]},
            headers=token_headers,
        )
        assert unknown_msg_ack.status_code == 404
        assert unknown_msg_ack.json()["detail"]["code"] == "MESSAGE_NOT_FOUND"
        unknown_dispatch_ack = client.post(
            f"/internal/orchestration/messages/{sent_msg['id']}/ack",
            json={"dispatch_id": "dsp_missing"},
            headers=token_headers,
        )
        assert unknown_dispatch_ack.status_code == 404
        assert unknown_dispatch_ack.json()["detail"]["code"] == "DISPATCH_NOT_FOUND"

        # worker 发消息：按派发身份发言；地址、线程与在途校验。
        to_coord = client.post(
            send_internal,
            json={"subject": "进展", "body": "完成一半", "to": "user"},
            headers=token_headers,
        )
        assert to_coord.status_code == 200, to_coord.text
        worker_msg = to_coord.json()["message"]
        assert worker_msg["from"] == "cli:claude-code" and worker_msg["to"] == "user"
        assert worker_msg["payload"]["dispatch_id"] == active["id"]
        assert worker_msg["payload"]["task_id"] == "msg1"
        assert worker_msg["reply_to"] is None
        own_msg_ack = client.post(
            f"/internal/orchestration/messages/{worker_msg['id']}/ack",
            json={"dispatch_id": active["id"]},
            headers=token_headers,
        )
        assert own_msg_ack.status_code == 404
        assert own_msg_ack.json()["detail"]["code"] == "MESSAGE_NOT_FOUND"

        for raw_to, expected_to in (
            ("@all", "@all"),
            (f"run:{run['id']}", f"run:{run['id']}"),
            (f"dispatch:{active['id']}", f"dispatch:{active['id']}"),
            ("cli:claude-code", "cli:claude-code"),
            ("", "user"),
        ):
            sent_worker = client.post(
                send_internal,
                json={"subject": "进展", "to": raw_to, "reply_to": sent_msg["id"]},
                headers=token_headers,
            )
            assert sent_worker.status_code == 200, f"{raw_to}: {sent_worker.text}"
            assert sent_worker.json()["message"]["to"] == expected_to
            assert sent_worker.json()["message"]["reply_to"] == sent_msg["id"]
        worker_bad_run = client.post(
            send_internal, json={"subject": "x", "to": "run:missing"}, headers=token_headers
        )
        assert worker_bad_run.status_code == 404
        assert worker_bad_run.json()["detail"]["code"] == "RUN_NOT_FOUND"
        worker_bad_dispatch = client.post(
            send_internal,
            json={"subject": "x", "to": "dispatch:dsp_missing"},
            headers=token_headers,
        )
        assert worker_bad_dispatch.status_code == 404
        assert worker_bad_dispatch.json()["detail"]["code"] == "DISPATCH_NOT_FOUND"
        worker_closed = client.post(
            send_internal,
            json={"subject": "x", "to": f"dispatch:{done['id']}"},
            headers=token_headers,
        )
        assert worker_closed.status_code == 409
        assert worker_closed.json()["detail"]["code"] == "DISPATCH_NOT_ACTIVE"
        for bad_to in ("nobody", "@claude-code"):
            worker_bad_addr = client.post(
                send_internal, json={"subject": "x", "to": bad_to}, headers=token_headers
            )
            assert worker_bad_addr.status_code == 400, bad_to
            assert worker_bad_addr.json()["detail"]["code"] == "INVALID_ADDRESS"
        worker_bad_reply = client.post(
            send_internal,
            json={"subject": "x", "to": "user", "reply_to": "msg_missing"},
            headers=token_headers,
        )
        assert worker_bad_reply.status_code == 404
        assert worker_bad_reply.json()["detail"]["code"] == "MESSAGE_NOT_FOUND"
        worker_done_type = client.post(
            send_internal, json={"subject": "x", "type": "worker_done"}, headers=token_headers
        )
        assert worker_done_type.status_code == 422
        unknown_dispatch_send = client.post(
            "/internal/orchestration/dispatches/dsp_missing/messages",
            json={"subject": "x"},
            headers=token_headers,
        )
        assert unknown_dispatch_send.status_code == 404
        assert unknown_dispatch_send.json()["detail"]["code"] == "DISPATCH_NOT_FOUND"
        closed_dispatch_send = client.post(
            f"/internal/orchestration/dispatches/{done['id']}/messages",
            json={"subject": "x"},
            headers=token_headers,
        )
        assert closed_dispatch_send.status_code == 409
        assert closed_dispatch_send.json()["detail"]["code"] == "DISPATCH_NOT_ACTIVE"

        # —— 管理员 ack：只在读者收件箱内可确认；逐读者回执可见 ——
        ack_url = f"/sessions/{sid}/orchestration/messages"
        ack_user = client.post(
            f"{ack_url}/{coord_msg['id']}/ack",
            json={"reader": "user", "ack": True},
            headers=headers,
        )
        assert ack_user.status_code == 200, ack_user.text
        assert ack_user.json()["reader"] == "user"
        user_receipt = next(r for r in ack_user.json()["receipts"] if r["reader"] == "user")
        assert user_receipt["acked_at"] is not None
        not_in_inbox = client.post(
            f"{ack_url}/{sent_msg['id']}/ack",
            json={"reader": "user"},
            headers=headers,
        )
        assert not_in_inbox.status_code == 404
        assert not_in_inbox.json()["detail"]["code"] == "MESSAGE_NOT_FOUND"
        unknown_ack_msg = client.post(
            f"{ack_url}/msg_missing/ack", json={"reader": "user"}, headers=headers
        )
        assert unknown_ack_msg.status_code == 404
        assert unknown_ack_msg.json()["detail"]["code"] == "MESSAGE_NOT_FOUND"
        ack_by_dispatch_reader = client.post(
            f"{ack_url}/{coord_msg['id']}/ack",
            json={"reader": f"dispatch:{active['id']}"},
            headers=headers,
        )
        assert ack_by_dispatch_reader.status_code == 404


async def test_orchestration_message_waiting_delivery_reply_to_and_resume_prompt(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """ask 与消息联动（#23）：等待答复期间的消息不打断，答复（可 reply_to 自动答复）唤醒时一并投递。"""
    executable = _fake_cli(tmp_path)
    monkeypatch.setenv("UA_ORCH_SUPERVISOR_INTERVAL", "0.05")
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(tmp_path / "cli.jsonl"))
    app = await _build_app(tmp_path, [_card("claude-code", "Claude Code", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    data_dir = tmp_path / ".ua"
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "cli:claude-code"}], title="消息联动群"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        first = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "@claude-code REPORT_OK ASK_ME 先问再做"},
            headers=headers,
        )
        assert first.status_code == 200, first.text
        outcome = first.json()["results"][0]
        assert outcome["report"] is None
        asked = outcome["question"]
        assert asked["status"] == "pending"

        view = client.get(f"/sessions/{sid}/orchestration", headers=headers).json()
        task = next(item for item in view["tasks"] if "ASK_ME" in (item["spec"] or ""))
        dispatch = task["dispatches"][0]
        assert dispatch["status"] == "waiting"
        question_mail = next(m for m in view["messages"] if m["type"] == "question")
        assert question_mail["payload"]["question_id"] == asked["id"]
        run_id = view["run"]["id"]

        # 同 run 再挂一个在途派发：验证「回复提问时不能指定别的派发」。
        store = OrchestrationStore(data_dir)
        try:
            store.create_task(run_id, "并行任务", task_id="parallel1")
            other = store.start_dispatch(
                run_id,
                "parallel1",
                session_id=sid,
                participant="cli:claude-code",
                mode="readonly",
            )
        finally:
            store.close()

        msgs_url = f"/sessions/{sid}/orchestration/messages"
        wrong_target = client.post(
            msgs_url,
            json={
                "subject": "答复",
                "body": "方案A",
                "to": f"dispatch:{other['id']}",
                "reply_to": question_mail["id"],
            },
            headers=headers,
        )
        assert wrong_target.status_code == 400
        assert wrong_target.json()["detail"]["code"] == "INVALID_ADDRESS"
        still_pending = client.get(
            f"/sessions/{sid}/orchestration/questions?status=pending", headers=headers
        )
        assert still_pending.json()["questions"][0]["id"] == asked["id"]

        # 等待答复期间给该派发/群组发消息：不打断（等答复一并投递）。
        to_dispatch = client.post(
            msgs_url,
            json={
                "subject": "补充要求",
                "body": "先写测试",
                "to": f"dispatch:{dispatch['id']}",
            },
            headers=headers,
        )
        assert to_dispatch.status_code == 200, to_dispatch.text
        to_dispatch_body = to_dispatch.json()
        extra_msg = to_dispatch_body["message"]
        assert to_dispatch_body["deliveries"] == [
            {
                "dispatch_id": dispatch["id"],
                "participant": "cli:claude-code",
                "dispatch_status": "waiting",
                "pending_question": asked["id"],
                "wake_requested": False,
            }
        ]
        to_all = client.post(
            msgs_url,
            json={"subject": "群里通知", "body": "注意时间", "to": "@all"},
            headers=headers,
        )
        assert to_all.status_code == 200, to_all.text
        all_delivery = [
            item for item in to_all.json()["deliveries"] if item["dispatch_id"] == dispatch["id"]
        ]
        assert all_delivery and all_delivery[0]["pending_question"] == asked["id"]
        assert all_delivery[0]["wake_requested"] is False

        await asyncio.sleep(0.3)
        assert len(_jsonl(tmp_path / "cli.jsonl")) == 1

        # 用消息回复提问邮件 = 自动答复并唤醒同一 worker。
        auto = client.post(
            msgs_url,
            json={"subject": "答复", "body": "方案A", "reply_to": question_mail["id"]},
            headers=headers,
        )
        assert auto.status_code == 200, auto.text
        auto_body = auto.json()
        assert auto_body["auto_answered"] == asked["id"]
        assert auto_body["question"]["status"] == "answered"
        assert auto_body["question"]["answer"] == "方案A"
        assert auto_body["message"]["reply_to"] == question_mail["id"]
        assert auto_body["dispatch"]["id"] == dispatch["id"]
        assert auto_body["task"]["id"] == task["id"]
        assert auto_body["deliveries"][0]["dispatch_id"] == dispatch["id"]
        assert auto_body["deliveries"][0]["wake_requested"] is True

        def completed_later(payload: dict[str, Any]) -> bool:
            tasks = {item["id"]: item for item in payload["tasks"]}
            target = tasks.get(task["id"])
            return target is not None and target["status"] == "completed"

        final = await _wait_orchestration(client, sid, headers, completed_later)
        final_task = next(item for item in final["tasks"] if item["id"] == task["id"])
        assert len(final_task["dispatches"]) == 1
        final_dispatch = final_task["dispatches"][0]
        assert final_dispatch["id"] == dispatch["id"]
        assert final_dispatch["attempt"] == 1
        assert final_dispatch["status"] == "completed"
        assert final_dispatch["outcome"] == "succeeded"
        assert final_task["result"] == "已完成评审"
        assert any(
            m["type"] == "status"
            and m["to"] == "cli:claude-code"
            and m["reply_to"] == question_mail["id"]
            and "方案A" in m["body"]
            for m in final["messages"]
        )

        # 续跑提示词同时带上答复与等待期间收到的消息。
        invocations = _jsonl(tmp_path / "cli.jsonl")
        assert len(invocations) == 2
        assert "--resume" in invocations[1]["args"]
        resume_prompt = invocations[1]["prompt"]
        assert "【提问已获答复】" in resume_prompt and "方案A" in resume_prompt
        assert "【等待期间收到的消息】" in resume_prompt
        assert "补充要求" in resume_prompt and "先写测试" in resume_prompt
        assert "群里通知" in resume_prompt and "注意时间" in resume_prompt
        assert "worker_done" not in resume_prompt

        # 随答复投递过的消息已为该派发读者落已读回执。
        store = OrchestrationStore(data_dir)
        try:
            receipts = store.message_receipts(extra_msg["id"])
        finally:
            store.close()
        worker_receipt = next(r for r in receipts if r["reader"] == f"dispatch:{dispatch['id']}")
        assert worker_receipt["read_at"] is not None

        # 群聊记录里带上「给 … 的消息」提示，且不出现提问块标记。
        detail = client.get(f"/sessions/{sid}", headers=headers)
        assert detail.status_code == 200, detail.text
        events = detail.json().get("events", [])
        assert any(
            "（给 " in json.dumps(e, ensure_ascii=False)
            and "的消息）" in json.dumps(e, ensure_ascii=False)
            for e in events
        )
        assert all("===WORKER_QUESTION===" not in json.dumps(e, ensure_ascii=False) for e in events)


async def test_builtin_agent_drives_orchestration_with_tools(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """内置 `builtin:amo` 用 orchestration_* 工具驱动编排（M4 任务 #24）。

    - 群聊顶层：调 `orchestration_task_create(assignee="amo")` 建任务并自动派发；
    - 监督器把任务派发给内置 worker：它调 `orchestration_report` 结算任务；
    - 前置条件：Runtime 与 AppState 共用同一编排台账、内置技能 `orchestration` 常驻、
      提示词分别注入【编排工具】/【编排通道】。
    """
    monkeypatch.setenv("UA_ORCH_SUPERVISOR_INTERVAL", "0.05")
    monkeypatch.setenv("UA_ORCH_RETRY_DELAY", "0.05")
    app = await _build_app(
        tmp_path,
        [],
        scripts=[
            # 1) 顶层内置协调者：调 orchestration_task_create（assignee=amo）。
            tool_stream(
                [
                    (
                        "call-task",
                        "orchestration_task_create",
                        {"spec": "汇总一条结论", "title": "内置任务", "assignee": "amo"},
                    )
                ]
            ),
            text_stream("已安排任务"),
            # 2) 监督器派发给内置 worker：调 orchestration_report 结算。
            tool_stream(
                [
                    (
                        "call-report",
                        "orchestration_report",
                        {"outcome": "succeeded", "summary": "工具驱动完成"},
                    )
                ]
            ),
            text_stream("完成"),
        ],
    )
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        runtime = app.state.ua_runtime
        # Runtime 持有编排台账（HTTP 视图稍后读到的就是工具写进的同一份）。
        assert runtime.orchestration is not None
        # 内置技能常驻且可被发现。
        assert "orchestration" in runtime.skills.discoverable_names
        assert runtime.skills.get("orchestration") is not None

        created = client.post(
            "/sessions",
            json=_group_body([{"agent_id": "builtin:amo"}], title="内置编排群"),
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        dispatched = client.post(
            f"/sessions/{sid}/group/dispatch",
            json={"prompt": "安排一件事", "targets": ["builtin:amo"]},
            headers=headers,
        )
        assert dispatched.status_code == 200, dispatched.text
        body = dispatched.json()
        assert body["results"][0]["participant"] == "builtin:amo"
        assert body["results"][0]["status"] == "completed"
        assert body["results"][0]["text"] == "已安排任务"

        view = await _wait_orchestration(
            client,
            sid,
            headers,
            lambda payload: any(
                t["assignee"] == "builtin:amo" and t["status"] == "completed"
                for t in payload["tasks"]
            ),
        )
        task = next(t for t in view["tasks"] if t["assignee"] == "builtin:amo")
        assert task["title"] == "内置任务"
        assert task["status"] == "completed"
        assert task["result"] == "工具驱动完成"
        assert len(task["dispatches"]) == 1
        assert task["dispatches"][0]["outcome"] == "succeeded"

        # 提示词：顶层内置成员带【编排工具】，内置 worker 带【编排通道】+ 派发 id。
        detail = client.get(f"/sessions/{sid}", headers=headers)
        assert detail.status_code == 200, detail.text
        events = detail.json().get("events", [])
        output_sessions = [
            str(event["data"].get("output_session") or "")
            for event in events
            if event.get("type") == "group/turn" and event["data"].get("output_session")
        ]
        assert len(output_sessions) >= 2
        prompts: list[str] = []
        for sub_sid in output_sessions:
            sub = client.get(f"/sessions/{sub_sid}", headers=headers)
            assert sub.status_code == 200, sub.text
            prompts.append(json.dumps(sub.json(), ensure_ascii=False))
        blob = "\n".join(prompts)
        assert "【编排工具】" in blob
        assert "orchestration_task_create" in blob
        assert "【编排通道】" in blob
        assert "orchestration_report" in blob
        assert str(task["dispatches"][0]["id"]) in blob
