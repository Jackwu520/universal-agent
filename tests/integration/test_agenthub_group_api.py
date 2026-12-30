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

from fakes.fake_llm import FakeLlm, text_stream
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelCapability, ModelSelection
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
