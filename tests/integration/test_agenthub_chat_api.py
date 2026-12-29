"""外部智能体单聊（Agent Hub M1）接口冒烟：绑定、流式事件落盘、续聊、失败与取消辅助。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.model.registry import LlmRegistry, ModelCapability, ModelSelection
from universal_agent.security.permission import PermissionMode

_FAKE_CLI = r"""
import json
import os
import sys

args = sys.argv[1:]
log_path = os.environ.get("UA_FAKE_CLI_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args, ensure_ascii=False) + "\n")

prompt = args[args.index("-p") + 1] if "-p" in args and args.index("-p") + 1 < len(args) else ""
if prompt == "fail":
    print(json.dumps({
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "result": "boom",
    }), flush=True)
    sys.exit(1)

sid = args[args.index("--resume") + 1] if "--resume" in args else "sess-1"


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
    "message": {"id": f"msg_1_{sid}", "content": [{"type": "text", "text": "你好"}]},
})
out({
    "type": "assistant",
    "session_id": sid,
    "message": {
        "id": f"msg_2_{sid}",
        "content": [
            {"type": "tool_use", "id": f"toolu_{sid}", "name": "Bash", "input": {"command": "echo hi"}}
        ],
    },
})
out({
    "type": "user",
    "session_id": sid,
    "message": {"content": [{"type": "tool_result", "tool_use_id": f"toolu_{sid}", "content": "hi\n"}]},
})
out({
    "type": "assistant",
    "session_id": sid,
    "message": {"id": f"msg_3_{sid}", "content": [{"type": "text", "text": "完成了"}]},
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


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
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


async def _build_app(tmp_path: Path, items: list[dict[str, Any]]) -> Any:
    from fakes.fake_llm import FakeLlm

    settings = _settings(tmp_path)
    _write_agents(settings.data_dir, items)
    registry = LlmRegistry()
    registry.register(
        FakeLlm([]),
        name="fake",
        make_default=ModelSelection(
            provider="fake",
            model="agenthub-chat-test",
            capability=ModelCapability(image_input=True),
        ),
    )
    runtime = await Runtime.create(settings, llm=registry)
    return create_app(settings, runtime=runtime)


def _read_sse(client: TestClient, url: str, payload: dict[str, Any], headers: dict[str, str]):
    frames: list[dict[str, Any]] = []
    with client.stream("POST", url, json=payload, headers=headers) as response:
        assert response.status_code == 200, response.read()
        for line in response.iter_lines():
            if line.startswith("data: "):
                frames.append(json.loads(line[len("data: ") :]))
    return frames


async def test_external_agent_chat_stream_persist_resume_and_fail(
    tmp_path: Path, monkeypatch: Any
) -> None:
    executable = _fake_cli(tmp_path)
    app = await _build_app(
        tmp_path,
        [_card("claude-code", "Claude Code", executable), _card("codex", "Codex", executable)],
    )
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    cli_log = tmp_path / "cli.jsonl"
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(cli_log))

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        # 1) 发现视图标记各智能体是否已适配单聊。
        listed = client.get("/agenthub/agents", headers=headers)
        assert listed.status_code == 200, listed.text
        cards = {item["id"]: item for item in listed.json()["items"]}
        assert cards["claude-code"]["chat_supported"] is True
        assert cards["codex"]["chat_supported"] is True

        # 2) 未知会话的绑定请求是 404，不泄漏其他信息。
        missing = client.patch("/sessions/any/agent", json={"agent_id": None}, headers=headers)
        assert missing.status_code == 404

        created = client.post(
            "/sessions", json={"title": "外部智能体", "personal": True}, headers=headers
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]
        assert created.json().get("agent_id") is None

        # 未适配的智能体不能绑定（400）。
        unsupported = client.patch(
            f"/sessions/{sid}/agent", json={"agent_id": "gemini-cli"}, headers=headers
        )
        assert unsupported.status_code == 400
        assert unsupported.json()["detail"]["code"] == "AGENT_NOT_CHAT_SUPPORTED"

        bound = client.patch(
            f"/sessions/{sid}/agent", json={"agent_id": "claude-code"}, headers=headers
        )
        assert bound.status_code == 200, bound.text
        assert bound.json()["agent_id"] == "claude-code"
        assert bound.json().get("agent_thread") is None

        # 3) 流式一轮：帧序列覆盖文本增量、工具与收尾。
        frames = _read_sse(
            client, f"/sessions/{sid}/stream", {"text": "hi", "attachments": []}, headers
        )
        types = [frame["type"] for frame in frames]
        assert types[0] == "agent/turn-start"
        assert "agent/chunk" in types
        chunks = [frame["data"]["chunk"] for frame in frames if frame["type"] == "agent/chunk"]
        assert chunks[0]["type"] == "text-delta" and chunks[0]["text"] == "你好"
        assert types.count("agent/assistant") == 2
        assert types.count("agent/tool-start") == 1
        assert types.count("agent/tool-finish") == 1
        tool_start = next(f for f in frames if f["type"] == "agent/tool-start")["data"]
        assert tool_start["name"] == "Bash"
        assert tool_start["arguments"] == {"command": "echo hi"}
        assert types[-1] == "agent/turn-end"
        finish = frames[-1]["data"]
        assert finish["reason"] == "completed"
        assert finish["usage"]["output_tokens"] == 5

        # 4) 落盘可回看：元数据带线程 id，事件含助手消息、工具调用/结果与收尾。
        detail = client.get(f"/sessions/{sid}", headers=headers)
        assert detail.status_code == 200
        body = detail.json()
        assert body["meta"]["agent_id"] == "claude-code"
        assert body["meta"]["agent_thread"] == "sess-1"
        event_types = [event["type"] for event in body["events"]]
        for expected in (
            "user/message",
            "turn/start",
            "assistant/message",
            "tool/call",
            "tool/start",
            "tool/result",
            "step/end",
            "turn/end",
        ):
            assert expected in event_types, event_types
        turn_end = next(e for e in body["events"] if e["type"] == "turn/end")
        assert turn_end["data"]["reason"] == "completed"
        assert turn_end["data"]["usage"]["output_tokens"] == 5

        # 5) 第二轮自动续聊：命令行带 --resume <线程 id>。
        second = _read_sse(
            client, f"/sessions/{sid}/stream", {"text": "继续", "attachments": []}, headers
        )
        assert second[-1]["type"] == "agent/turn-end"
        assert second[-1]["data"]["reason"] == "completed"
        invocations = [
            json.loads(line) for line in cli_log.read_text(encoding="utf-8").splitlines()
        ]
        assert len(invocations) == 2
        assert "--resume" not in invocations[0]
        assert "--resume" in invocations[1]
        resume_at = invocations[1].index("--resume")
        assert invocations[1][resume_at + 1] == "sess-1"
        assert "继续" in invocations[1]

        # 6) CLI 报错：错误提示帧 + turn/end reason=error。
        failed = _read_sse(
            client, f"/sessions/{sid}/stream", {"text": "fail", "attachments": []}, headers
        )
        notices = [f for f in failed if f["type"] == "agent/notice"]
        assert notices and "boom" in notices[0]["data"]["text"]
        end = failed[-1]
        assert end["type"] == "agent/turn-end"
        assert end["data"]["reason"] == "error"
        assert end["data"]["error"]["code"] == "EXTERNAL_AGENT_FAILED"

        # 7) 空闲时状态接口：外部会话无常驻 Agent，但空闲应报 idle。
        status = client.get(f"/sessions/{sid}/status", headers=headers)
        assert status.status_code == 200
        assert status.json()["status"] == "idle"
        assert status.json()["resident"] is False

        # 8) 解绑回到内置阿墨：清掉旧线程 id。
        rebound = client.patch(f"/sessions/{sid}/agent", json={"agent_id": None}, headers=headers)
        assert rebound.status_code == 200
        assert rebound.json().get("agent_id") is None
        assert rebound.json().get("agent_thread") is None


async def test_external_agent_create_validation_and_sync_messages(
    tmp_path: Path, monkeypatch: Any
) -> None:
    executable = _fake_cli(tmp_path)
    app = await _build_app(
        tmp_path,
        [
            _card("claude-code", "Claude Code", executable),
            _card("codex", "Codex", executable, available=False),
        ],
    )
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        # 未安装/不可用的智能体：建会话与绑定都拒绝（409）。
        denied = client.post(
            "/sessions",
            json={"title": "x", "personal": True, "agent_id": "codex"},
            headers=headers,
        )
        assert denied.status_code == 409
        assert denied.json()["detail"]["code"] == "AGENT_UNAVAILABLE"

        created = client.post("/sessions", json={"title": "x", "personal": True}, headers=headers)
        sid = created.json()["session_id"]
        denied_bind = client.patch(
            f"/sessions/{sid}/agent", json={"agent_id": "codex"}, headers=headers
        )
        assert denied_bind.status_code == 409
        assert denied_bind.json()["detail"]["code"] == "AGENT_UNAVAILABLE"

        # 建会话时直接绑定外部智能体。
        direct = client.post(
            "/sessions",
            json={"title": "直接绑定", "personal": True, "agent_id": "claude-code"},
            headers=headers,
        )
        assert direct.status_code == 200, direct.text
        assert direct.json()["agent_id"] == "claude-code"
        sid = direct.json()["session_id"]

        # 非流式 /messages 对绑定了外部智能体的会话同样可用（脚本便利路径）。
        result = client.post(f"/sessions/{sid}/messages", json={"text": "hi"}, headers=headers)
        assert result.status_code == 200, result.text
        payload = result.json()
        assert payload["reason"] == "completed"
        assert payload["text"] == "你好完成了"
        assert payload["usage"]["input_tokens"] == 12


async def test_codex_chat_runs_via_appserver_and_resumes_thread(
    tmp_path: Path, monkeypatch: Any
) -> None:
    executable = _fake_app_server(tmp_path)
    app = await _build_app(tmp_path, [_card("codex", "Codex", executable)])
    headers = {"x-ua-control-token": app.state.admin_token}  # type: ignore[attr-defined]
    as_log = tmp_path / "as.jsonl"
    monkeypatch.setenv("UA_FAKE_AS_LOG", str(as_log))
    monkeypatch.setenv("UA_CODEX_APPSERVER", "1")

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        created = client.post(
            "/sessions",
            json={"title": "Codex", "personal": True, "agent_id": "codex"},
            headers=headers,
        )
        assert created.status_code == 200, created.text
        sid = created.json()["session_id"]

        # 首轮流式：增量、用量、收尾帧与 thread id 落盘。
        frames = _read_sse(
            client, f"/sessions/{sid}/stream", {"text": "hi", "attachments": []}, headers
        )
        types = [frame["type"] for frame in frames]
        assert types[0] == "agent/turn-start" and types[-1] == "agent/turn-end"
        chunks = [f["data"]["chunk"]["text"] for f in frames if f["type"] == "agent/chunk"]
        assert chunks == ["你", "好"]
        finish = frames[-1]["data"]
        assert finish["reason"] == "completed"
        assert finish["usage"]["input_tokens"] == 7
        assert finish["usage"]["output_tokens"] == 3
        detail = client.get(f"/sessions/{sid}", headers=headers).json()
        assert detail["meta"]["agent_id"] == "codex"
        assert detail["meta"]["agent_thread"] == "th-1"

        # 第二轮：复用同一常驻 app-server 进程，thread/resume 回原线程。
        second = _read_sse(
            client, f"/sessions/{sid}/stream", {"text": "继续", "attachments": []}, headers
        )
        assert second[-1]["type"] == "agent/turn-end"
        assert second[-1]["data"]["reason"] == "completed"
        entries = [
            json.loads(line)
            for line in as_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len([e for e in entries if e.get("boot")]) == 1
        methods = [e["method"] for e in entries if e.get("method") and e["method"] != "initialized"]
        assert methods.count("initialize") == 1
        assert methods.count("thread/start") == 1
        assert methods.count("thread/resume") == 1
        assert methods.count("turn/start") == 2
        resume = next(e for e in entries if e.get("method") == "thread/resume")
        assert resume["params"]["threadId"] == "th-1"
