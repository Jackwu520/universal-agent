"""Codex 常驻 app-server（Agent Hub · Orca 方案）单测。

覆盖：通知 → CliEvent 翻译（增量/工具/用量/终局/服务端请求拒绝）、代理环境清理、
进程池复用与重建、执行器经 app-server 完成首轮与续聊、工具失败与中断取消、
进程崩溃与超时，以及关闭开关 / 启动失败时回退 `codex exec`。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from universal_agent.agenthub import appserver
from universal_agent.agenthub.adapters import (
    CliFinished,
    CliMessageDone,
    CliNotice,
    CliReasoning,
    CliText,
    CliToolEnd,
    CliToolStart,
    CliUsage,
    CodexAppServerTranslator,
)
from universal_agent.agenthub.appserver import (
    SERVER_REQUEST_DECISION,
    SERVER_REQUEST_DENIED,
    CodexAppServerError,
    CodexAppServerPool,
    close_codex_pool,
    codex_subprocess_env,
)
from universal_agent.agenthub.runner import (
    ExternalRunHandle,
    appserver_enabled,
    codex_sandbox_policy,
    run_external_turn,
)
from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.ids import new_session_id
from universal_agent.session.events import SessionEventType
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore

_FAKE_APP_SERVER_SCRIPT = (
    Path(__file__).resolve().parent.parent / "fakes" / "codex_fake_app_server.py"
)

_FAKE_CODEX_EXEC = r"""
import json
import os
import sys

args = sys.argv[1:]
log_path = os.environ.get("UA_FAKE_CLI_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args, ensure_ascii=False) + "\n")


def out(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


out({"type": "thread.started", "thread_id": "exec-th-1"})
out({"type": "turn.started"})
out({
    "type": "item.completed",
    "item": {"id": "i1", "type": "agent_message", "text": "兜底回答"},
})
out({"type": "turn.completed", "usage": {"input_tokens": 4, "output_tokens": 2}})
"""

_FAKE_FALLBACK_CODEX = r"""
import json
import sys

if len(sys.argv) > 1 and sys.argv[1] == "app-server":
    sys.stdin.readline()
    print(json.dumps({"id": 1, "error": {"code": -32600, "message": "app-server disabled"}}), flush=True)
    sys.exit(1)

log_path = __import__("os").environ.get("UA_FAKE_CLI_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\n")


def out(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


out({"type": "thread.started", "thread_id": "exec-th-fallback"})
out({
    "type": "item.completed",
    "item": {"id": "i1", "type": "agent_message", "text": "回退回答"},
})
out({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})
"""


def _launcher(tmp_path: Path, name: str, script_text: str) -> str:
    """把脚本内容落成 .py 并生成跨平台启动器（Windows `.cmd` / POSIX sh）。"""
    script = tmp_path / f"{name}.py"
    script.write_text(script_text, encoding="utf-8")
    if os.name == "nt":
        launcher = tmp_path / f"{name}.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        launcher = tmp_path / name
        launcher.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8"
        )
        launcher.chmod(0o755)
    return str(launcher)


def _fake_app_server(tmp_path: Path) -> str:
    """生成调用 `tests/fakes/codex_fake_app_server.py` 的启动器。"""
    if os.name == "nt":
        launcher = tmp_path / "fake_codex.cmd"
        launcher.write_text(
            f'@"{sys.executable}" "{_FAKE_APP_SERVER_SCRIPT}" %*\r\n', encoding="utf-8"
        )
    else:
        launcher = tmp_path / "fake_codex"
        launcher.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{_FAKE_APP_SERVER_SCRIPT}" "$@"\n',
            encoding="utf-8",
        )
        launcher.chmod(0o755)
    return str(launcher)


def _log_entries(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


async def _new_codex_log(tmp_path: Path) -> tuple[SessionLog, JsonlStore]:
    store = JsonlStore(tmp_path / "sessions")
    clock = FrozenClock(datetime(2026, 12, 28, 12, 0, tzinfo=UTC))
    log = await SessionLog.create(
        store, clock, session_id=new_session_id(), cwd=str(tmp_path), agent_id="codex"
    )
    return log, store


async def _noop_emit(_name: str, _payload: Any) -> None:
    return None


@pytest.fixture
async def closed_pool() -> AsyncIterator[None]:
    """每个用例结束后关掉本事件循环的常驻进程表，避免遗留子进程。"""
    yield
    await close_codex_pool()


def _notif(method: str, **params: Any) -> dict[str, Any]:
    return {"method": method, "params": params}


# —— 翻译器 ——


def test_translator_maps_text_tools_usage_and_terminal_event() -> None:
    tr = CodexAppServerTranslator(turn_id="tu-1", thread_id="th-1")
    events: list[Any] = []

    def feed(msg: dict[str, Any]) -> list[Any]:
        got = tr.handle(msg)
        events.extend(got)
        return got

    # 其他回合 / 其他线程的通知一律忽略。
    assert (
        feed(
            _notif(
                "item/agentMessage/delta", threadId="th-1", turnId="tu-x", itemId="m1", delta="x"
            )
        )
        == []
    )
    assert (
        feed(
            _notif(
                "item/agentMessage/delta", threadId="th-2", turnId="tu-1", itemId="m1", delta="x"
            )
        )
        == []
    )
    assert (
        feed(_notif("turn/started", threadId="th-1", turn={"id": "tu-1", "status": "inProgress"}))
        == []
    )

    # 中间播报（commentary）整体丢弃：群聊只要最终答复。
    feed(
        _notif(
            "item/started",
            threadId="th-1",
            turnId="tu-1",
            item={"type": "agentMessage", "id": "c1", "text": "", "phase": "commentary"},
        )
    )
    feed(
        _notif(
            "item/agentMessage/delta",
            threadId="th-1",
            turnId="tu-1",
            itemId="c1",
            delta="正在执行命令",
        )
    )
    feed(
        _notif(
            "item/completed",
            threadId="th-1",
            turnId="tu-1",
            item={
                "type": "agentMessage",
                "id": "c1",
                "text": "正在执行命令",
                "phase": "commentary",
            },
        )
    )
    assert not any(isinstance(e, CliText) for e in events)

    # 正式答复只取增量，item/completed 不再补整段。
    feed(
        _notif(
            "item/started",
            threadId="th-1",
            turnId="tu-1",
            item={"type": "agentMessage", "id": "m1", "text": "", "phase": "final_answer"},
        )
    )
    feed(_notif("item/agentMessage/delta", threadId="th-1", turnId="tu-1", itemId="m1", delta="你"))
    feed(_notif("item/agentMessage/delta", threadId="th-1", turnId="tu-1", itemId="m1", delta="好"))
    feed(
        _notif(
            "item/completed",
            threadId="th-1",
            turnId="tu-1",
            item={"type": "agentMessage", "id": "m1", "text": "你好", "phase": "final_answer"},
        )
    )
    assert [e.text for e in events if isinstance(e, CliText)] == ["你", "好"]
    assert sum(isinstance(e, CliMessageDone) for e in events) == 1

    # 思考增量直接透传。
    feed(
        _notif(
            "item/reasoning/textDelta",
            threadId="th-1",
            turnId="tu-1",
            itemId="r1",
            delta="先看代码",
        )
    )
    assert CliReasoning("先看代码") in events

    # 命令执行失败：started 给开始，completed 给失败结果（exitCode 非 0 → ok=False）。
    feed(
        _notif(
            "item/started",
            threadId="th-1",
            turnId="tu-1",
            item={
                "type": "commandExecution",
                "id": "e1",
                "command": "false",
                "status": "inProgress",
            },
        )
    )
    feed(
        _notif(
            "item/completed",
            threadId="th-1",
            turnId="tu-1",
            item={
                "type": "commandExecution",
                "id": "e1",
                "command": "false",
                "status": "failed",
                "exitCode": -1,
                "aggregatedOutput": "命令失败",
            },
        )
    )
    starts = [e for e in events if isinstance(e, CliToolStart)]
    assert [(s.call_id, s.name, s.arguments) for s in starts] == [
        ("e1", "shell", {"command": "false"})
    ]
    ends = [e for e in events if isinstance(e, CliToolEnd)]
    assert len(ends) == 1 and ends[0].call_id == "e1"
    assert ends[0].ok is False and "命令失败" in ends[0].output

    # MCP 工具只有 completed（没有 started）：自动补开始，再给成功结果。
    feed(
        _notif(
            "item/completed",
            threadId="th-1",
            turnId="tu-1",
            item={
                "type": "mcpToolCall",
                "id": "mcp-1",
                "server": "node_repl",
                "tool": "js",
                "status": "completed",
                "arguments": {"code": "1+1"},
                "result": [{"type": "text", "text": "2"}],
            },
        )
    )
    mcp_start = next(e for e in events if isinstance(e, CliToolStart) and e.call_id == "mcp-1")
    assert mcp_start.name == "node_repl.js" and mcp_start.arguments == {"code": "1+1"}
    mcp_end = next(e for e in events if isinstance(e, CliToolEnd) and e.call_id == "mcp-1")
    assert mcp_end.ok is True and mcp_end.output == "2"

    # 用量：优先本回合 last，而非累计 total。
    feed(
        _notif(
            "thread/tokenUsage/updated",
            threadId="th-1",
            turnId="tu-1",
            tokenUsage={
                "last": {"inputTokens": 7, "cachedInputTokens": 2, "outputTokens": 3},
                "total": {"inputTokens": 100, "outputTokens": 50},
            },
        )
    )
    usage = next(e for e in events if isinstance(e, CliUsage))
    assert (
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
    ) == (7, 3, 2, 0)

    done = feed(
        _notif(
            "turn/completed",
            threadId="th-1",
            turn={"id": "tu-1", "status": "completed", "items": []},
        )
    )
    assert isinstance(done[-1], CliFinished) and done[-1].ok is True
    assert tr.terminal is True and tr.finished is done[-1]

    # 终局之后（含重复的 turn/completed）不再产出事件。
    assert (
        feed(
            _notif(
                "item/agentMessage/delta", threadId="th-1", turnId="tu-1", itemId="m9", delta="多余"
            )
        )
        == []
    )
    assert (
        feed(_notif("turn/completed", threadId="th-1", turn={"id": "tu-1", "status": "failed"}))
        == []
    )


def test_translator_falls_back_to_completed_text_and_reports_failures() -> None:
    # 没有任何增量时，completed 里的整段文本要补发出来（否则只剩空答复）。
    tr = CodexAppServerTranslator(turn_id="tu-2")
    emitted = tr.handle(
        {
            "method": "item/completed",
            "params": {
                "turnId": "tu-2",
                "item": {"type": "agentMessage", "id": "m1", "text": "整段回答"},
            },
        }
    )
    assert CliText("整段回答") in emitted and CliMessageDone() in emitted
    assert tr.terminal is False

    # 思考同理：没有增量时用 completed 的 text / summary 兜底。
    thinking = tr.handle(
        {
            "method": "item/completed",
            "params": {
                "turnId": "tu-2",
                "item": {
                    "type": "reasoning",
                    "id": "r1",
                    "summary": [{"type": "text", "text": "要点"}],
                },
            },
        }
    )
    assert CliReasoning("要点") in thinking

    # turn/failed：错误信息透出。
    failed = tr.handle(
        {"method": "turn/failed", "params": {"turnId": "tu-2", "error": {"message": "boom"}}}
    )
    finished = failed[-1]
    assert isinstance(finished, CliFinished) and finished.ok is False
    assert "boom" in (finished.error or "")
    assert tr.terminal is True


@pytest.mark.parametrize(
    ("status", "expected_error"),
    [
        ("interrupted", "中断"),
        ("failed", "Codex 执行失败"),
        ("cancelled", "Codex 回合结束状态：cancelled"),
    ],
)
def test_translator_maps_non_completed_turn_states(status: str, expected_error: str) -> None:
    tr = CodexAppServerTranslator(turn_id="tu-3", thread_id="th-3")
    events = tr.handle(
        _notif("turn/completed", threadId="th-3", turn={"id": "tu-3", "status": status})
    )
    finished = events[-1]
    assert isinstance(finished, CliFinished) and finished.ok is False
    assert expected_error in (finished.error or "")
    assert tr.terminal is True

    # turn/completed 自带的 error 文本优先用于 failed 状态。
    tr2 = CodexAppServerTranslator(turn_id="tu-4")
    events2 = tr2.handle(
        _notif(
            "turn/completed",
            turn={"id": "tu-4", "status": "failed", "error": {"message": "quota exceeded"}},
        )
    )
    assert "quota exceeded" in (events2[-1].error or "")


def test_translator_surfaces_server_request_denied_and_error_notices() -> None:
    tr = CodexAppServerTranslator(turn_id="tu-5", thread_id="th-5")
    denied = tr.handle(
        {
            "method": SERVER_REQUEST_DENIED,
            "params": {"request": "item/commandExecution/requestApproval", "threadId": "th-5"},
        }
    )
    assert len(denied) == 1 and isinstance(denied[0], CliNotice)
    assert "item/commandExecution/requestApproval" in denied[0].text
    assert "不代为批准" in denied[0].text

    approved = tr.handle(
        {
            "method": SERVER_REQUEST_DECISION,
            "params": {
                "request": "item/commandExecution/requestApproval",
                "approved": True,
                "threadId": "th-5",
            },
        }
    )
    assert len(approved) == 1 and isinstance(approved[0], CliNotice)
    assert "已获用户批准" in approved[0].text
    rejected = tr.handle(
        {
            "method": SERVER_REQUEST_DECISION,
            "params": {
                "request": "item/commandExecution/requestApproval",
                "approved": False,
                "threadId": "th-5",
            },
        }
    )
    assert "已被用户拒绝" in rejected[0].text

    err = tr.handle(
        {"method": "error", "params": {"threadId": "th-5", "error": {"message": "rate limited"}}}
    )
    assert err == [CliNotice("rate limited")]
    # 未知方法不产出事件。
    assert tr.handle(_notif("warning", threadId="th-5", message="x")) == []


# —— 代理环境与运行开关 ——


def test_sanitize_proxy_env_strips_windows_proxy_and_falls_back_to_system_proxy() -> None:
    base = {
        "PATH": "C:/x",
        "HTTP_PROXY": "http://127.0.0.1:55105",
        "https_proxy": "http://bad:1",
        "NO_PROXY": "*",
        "UA_FAKE_AS_LOG": "a.jsonl",
    }
    # 非 Windows：原样保留（含宿主代理变量）。
    assert appserver._sanitize_proxy_env(base, is_windows=False, system_proxy="http://p:1") == base
    # Windows 且系统未启用代理：所有含 proxy 的变量都剥离，其余保留。
    assert appserver._sanitize_proxy_env(base, is_windows=True, system_proxy=None) == {
        "PATH": "C:/x",
        "UA_FAKE_AS_LOG": "a.jsonl",
    }
    # Windows 且系统启用代理：按系统代理重建，不残留沙箱注入的坏代理。
    proxied = appserver._sanitize_proxy_env(
        base, is_windows=True, system_proxy="http://127.0.0.1:7890"
    )
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert proxied[name] == "http://127.0.0.1:7890"
    assert proxied["NO_PROXY"] == proxied["no_proxy"] == "localhost,127.0.0.1,::1"
    assert "55105" not in json.dumps(proxied)


def test_parse_windows_proxy_handles_plain_and_per_protocol_forms() -> None:
    parse = appserver._parse_windows_proxy
    assert parse("127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert parse("http=127.0.0.1:7891;https=127.0.0.1:7892") == "http://127.0.0.1:7892"
    assert parse("http://proxy.local:8080/") == "http://proxy.local:8080"
    assert parse("   ") is None
    assert parse("") is None
    assert parse("http=;https=") is None


def test_codex_subprocess_env_preserves_unrelated_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(appserver, "_windows_system_proxy", lambda: None)
    base = {"PATH": "p", "UA_FAKE_AS_LOG": "x.jsonl", "HTTP_PROXY": "http://127.0.0.1:55105"}
    env = codex_subprocess_env(base)
    assert env["PATH"] == "p" and env["UA_FAKE_AS_LOG"] == "x.jsonl"
    if os.name == "nt":
        assert "HTTP_PROXY" not in env
    else:
        assert env == base


def test_appserver_enabled_flag_and_sandbox_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("UA_CODEX_APPSERVER", raising=False)
    assert appserver_enabled() is True
    for off in ("0", "false", "OFF", "no"):
        monkeypatch.setenv("UA_CODEX_APPSERVER", off)
        assert appserver_enabled() is False
    monkeypatch.setenv("UA_CODEX_APPSERVER", "1")
    assert appserver_enabled() is True

    assert codex_sandbox_policy(tmp_path, write=False) == {"type": "readOnly"}
    assert codex_sandbox_policy(tmp_path, write=True) == {
        "type": "workspaceWrite",
        "writableRoots": [str(tmp_path)],
        "networkAccess": False,
        "excludeTmpdirEnvVar": False,
        "excludeSlashTmp": False,
    }
    assert codex_sandbox_policy(None, write=True)["writableRoots"] == []


# —— 常驻连接与进程池 ——


async def test_pool_reuses_process_and_rebuilds_after_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_pool: None
) -> None:
    launcher = _fake_app_server(tmp_path)
    as_log = tmp_path / "as.jsonl"
    monkeypatch.setenv("UA_FAKE_AS_LOG", str(as_log))
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:55105")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:55105")
    pool = CodexAppServerPool()
    first = await pool.acquire(launcher, cwd=str(tmp_path))
    second = await pool.acquire(launcher, cwd=str(tmp_path))
    assert first is second and len(pool) == 1
    boots = [e for e in _log_entries(as_log) if e.get("boot")]
    assert len(boots) == 1
    assert boots[0]["argv"] == ["app-server"]
    if os.name == "nt":
        # 沙箱注入的坏代理没有带进子进程。
        assert "127.0.0.1:55105" not in json.dumps(boots[0]["proxy"])

    # 协议：initialize 之后可开线程、起回合、收增量与终局通知。
    thread_id = await first.thread_start(cwd=str(tmp_path))
    assert thread_id == "th-1"
    queue = first.register_thread(thread_id)
    with pytest.raises(CodexAppServerError):
        first.register_thread(thread_id)
    turn_id = await first.turn_start(thread_id, "hi", sandbox={"type": "readOnly"})
    assert turn_id == "tu-1"
    methods: list[str] = []
    while True:
        msg = await asyncio.wait_for(queue.get(), timeout=10)
        assert msg is not None, "app-server 意外退出"
        method = msg.get("method")
        if isinstance(method, str):
            methods.append(method)
            if method == "turn/completed":
                break
    first.unregister_thread(thread_id, queue)
    assert methods.count("item/agentMessage/delta") == 2
    entries = _log_entries(as_log)
    turn_request = next(e for e in entries if e.get("method") == "turn/start")
    assert turn_request["params"]["sandboxPolicy"] == {"type": "readOnly"}
    assert turn_request["params"]["input"] == [{"type": "text", "text": "hi"}]
    thread_request = next(e for e in entries if e.get("method") == "thread/start")
    assert thread_request["params"]["approvalPolicy"] == "never"
    assert thread_request["params"]["threadSource"] == "user"

    # 关掉后不再是活连接；再次 acquire 会重建新进程（旧 pid 不复用）。
    await first.close()
    assert first.alive() is False
    third = await pool.acquire(launcher, cwd=str(tmp_path))
    assert third is not first and third.alive() is True
    boots = [e for e in _log_entries(as_log) if e.get("boot")]
    assert len(boots) == 2
    assert boots[0]["pid"] != boots[1]["pid"]
    await pool.close()


async def test_client_rejects_server_requests_and_notifies_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_pool: None
) -> None:
    launcher = _fake_app_server(tmp_path)
    as_log = tmp_path / "as.jsonl"
    monkeypatch.setenv("UA_FAKE_AS_LOG", str(as_log))
    pool = CodexAppServerPool()
    client = await pool.acquire(launcher, cwd=str(tmp_path))
    thread_id = await client.thread_start()
    queue = client.register_thread(thread_id)
    turn_id = await client.turn_start(thread_id, "needapproval")
    translator = CodexAppServerTranslator(turn_id=turn_id, thread_id=thread_id)
    events: list[Any] = []
    while not translator.terminal:
        msg = await asyncio.wait_for(queue.get(), timeout=10)
        assert msg is not None, "app-server 意外退出"
        events.extend(translator.handle(msg))
    client.unregister_thread(thread_id, queue)

    notices = [e for e in events if isinstance(e, CliNotice)]
    assert notices and "item/commandExecution/requestApproval" in notices[0].text
    # 拒绝服务端请求后回合照常收尾，不会卡在审批上。
    assert translator.finished is not None and translator.finished.ok is True
    replies = [e["server_reply"] for e in _log_entries(as_log) if e.get("server_reply")]
    assert replies and replies[0]["id"] == 99
    assert replies[0]["error"]["code"] == -32000
    assert "不会自动批准" in replies[0]["error"]["message"]
    await pool.close()


async def test_client_routes_approval_requests_to_registered_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_pool: None
) -> None:
    launcher = _fake_app_server(tmp_path)
    as_log = tmp_path / "as.jsonl"
    monkeypatch.setenv("UA_FAKE_AS_LOG", str(as_log))
    pool = CodexAppServerPool()
    client = await pool.acquire(launcher, cwd=str(tmp_path))
    thread_id = await client.thread_start(approval_policy="on-request")

    seen: list[tuple[str, dict[str, Any]]] = []
    verdict = {"approved": True}

    async def handler(method: str, params: Any) -> bool:
        seen.append((method, dict(params)))
        return bool(verdict["approved"])

    async def run_turn_async() -> list[Any]:
        queue = client.register_thread(thread_id, on_server_request=handler)
        try:
            turn_id = await client.turn_start(
                thread_id, "needapproval", approval_policy="on-request"
            )
            translator = CodexAppServerTranslator(turn_id=turn_id, thread_id=thread_id)
            events: list[Any] = []
            while not translator.terminal:
                msg = await asyncio.wait_for(queue.get(), timeout=10)
                assert msg is not None, "app-server 意外退出"
                events.extend(translator.handle(msg))
            assert translator.finished is not None and translator.finished.ok is True
            return events
        finally:
            client.unregister_thread(thread_id, queue)

    events = await run_turn_async()
    assert seen and seen[0][0] == "item/commandExecution/requestApproval"
    assert seen[0][1]["threadId"] == thread_id
    assert seen[0][1]["command"] == "echo hi"
    notices = [e.text for e in events if isinstance(e, CliNotice)]
    assert any("已获用户批准" in text for text in notices)
    replies = [e["server_reply"] for e in _log_entries(as_log) if e.get("server_reply")]
    assert replies[0] == {"id": 99, "result": {"decision": "accept"}}

    verdict["approved"] = False
    events = await run_turn_async()
    assert len(seen) == 2
    notices = [e.text for e in events if isinstance(e, CliNotice)]
    assert any("已被用户拒绝" in text for text in notices)
    replies = [e["server_reply"] for e in _log_entries(as_log) if e.get("server_reply")]
    assert replies[1] == {"id": 100, "result": {"decision": "decline"}}
    await pool.close()


# —— 执行器（经 app-server） ——


async def test_codex_appserver_runner_end_to_end_and_thread_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_pool: None
) -> None:
    launcher = _fake_app_server(tmp_path)
    as_log = tmp_path / "as.jsonl"
    monkeypatch.setenv("UA_FAKE_AS_LOG", str(as_log))
    monkeypatch.setenv("UA_CODEX_APPSERVER", "1")
    log, store = await _new_codex_log(tmp_path)
    runtime = SimpleNamespace(store=store)
    emitted: list[tuple[str, Any]] = []

    async def emit(name: str, payload: Any) -> None:
        emitted.append((name, payload))

    first = await run_external_turn(
        runtime=runtime,
        log=log,
        agent_id="codex",
        executable=launcher,
        prompt="hi",
        emit=emit,
        handle=ExternalRunHandle("codex"),
        workdir=tmp_path,
        timeout_s=20,
    )
    assert str(first.reason) == "completed"
    assert first.text == "你好"
    assert first.usage.input_tokens == 7
    assert first.usage.output_tokens == 3
    assert first.usage.cache_read_tokens == 2
    assert first.error is None and first.partial is False
    names = [name for name, _ in emitted]
    assert names[0] == "agent/turn-start" and names[-1] == "agent/turn-end"
    assert names.count("agent/chunk") == 2
    assert names.count("agent/assistant") == 1
    meta = await store.read_meta(log.session_id)
    assert meta.agent_thread == "th-1"

    entries = _log_entries(as_log)
    assert [e["method"] for e in entries if "method" in e and e["method"] != "initialized"] == [
        "initialize",
        "thread/start",
        "turn/start",
    ]
    thread_request = next(e for e in entries if e.get("method") == "thread/start")
    assert thread_request["params"]["approvalPolicy"] == "never"
    assert thread_request["params"]["cwd"] == str(tmp_path)
    turn_request = next(e for e in entries if e.get("method") == "turn/start")
    assert turn_request["params"]["approvalPolicy"] == "never"
    assert turn_request["params"]["sandboxPolicy"] == {"type": "readOnly"}

    # 第二轮：复用同一常驻进程，thread/resume 回原线程，不新建子进程/线程。
    second = await run_external_turn(
        runtime=runtime,
        log=log,
        agent_id="codex",
        executable=launcher,
        prompt="继续",
        emit=emit,
        handle=ExternalRunHandle("codex"),
        workdir=tmp_path,
        timeout_s=20,
    )
    assert str(second.reason) == "completed" and second.text == "你好"
    entries = _log_entries(as_log)
    assert len([e for e in entries if e.get("boot")]) == 1
    methods = [e["method"] for e in entries if "method" in e and e["method"] != "initialized"]
    assert methods.count("initialize") == 1
    assert methods.count("thread/start") == 1
    assert methods.count("thread/resume") == 1
    assert methods.count("turn/start") == 2
    resume = next(e for e in entries if e.get("method") == "thread/resume")
    assert resume["params"]["threadId"] == "th-1"
    assert resume["params"]["excludeTurns"] is True
    assert resume["params"]["approvalPolicy"] == "never"
    turns = [e for e in entries if e.get("method") == "turn/start"]
    assert turns[1]["params"]["input"] == [{"type": "text", "text": "继续"}]


async def test_codex_appserver_runner_drops_commentary_and_reports_tool_and_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_pool: None
) -> None:
    launcher = _fake_app_server(tmp_path)
    as_log = tmp_path / "as.jsonl"
    monkeypatch.setenv("UA_FAKE_AS_LOG", str(as_log))
    monkeypatch.setenv("UA_CODEX_APPSERVER", "1")
    log, store = await _new_codex_log(tmp_path)
    runtime = SimpleNamespace(store=store)
    emitted: list[tuple[str, Any]] = []

    async def emit(name: str, payload: Any) -> None:
        emitted.append((name, payload))

    result = await run_external_turn(
        runtime=runtime,
        log=log,
        agent_id="codex",
        executable=launcher,
        prompt="tool commentary needapproval",
        emit=emit,
        handle=ExternalRunHandle("codex"),
        workdir=tmp_path,
        timeout_s=20,
    )
    assert str(result.reason) == "completed"
    # 中间播报被丢弃，最终答复只有「你好」。
    assert result.text == "你好"
    chunks = [payload.chunk.text for name, payload in emitted if name == "agent/chunk"]
    assert chunks == ["你", "好"]
    assert not any("中间播报" in text for text in chunks)

    events = await store.load(log.session_id)
    types = [str(event.type) for event in events]
    assert SessionEventType.TOOL_CALL.value in types
    assert SessionEventType.TOOL_RESULT.value in types
    tool_result = next(
        event for event in events if str(event.type) == SessionEventType.TOOL_RESULT.value
    )
    assert tool_result.data["code"] == "TOOL_FAILED"
    tool_call = next(
        event for event in events if str(event.type) == SessionEventType.TOOL_CALL.value
    )
    assert tool_call.data["name"] == "shell"

    notices = [payload.text for name, payload in emitted if name == "agent/notice"]
    assert any("requestApproval" in text and "不代为批准" in text for text in notices)


async def test_codex_appserver_runner_routes_approvals_when_handler_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_pool: None
) -> None:
    launcher = _fake_app_server(tmp_path)
    as_log = tmp_path / "as.jsonl"
    monkeypatch.setenv("UA_FAKE_AS_LOG", str(as_log))
    monkeypatch.setenv("UA_CODEX_APPSERVER", "1")
    log, store = await _new_codex_log(tmp_path)
    runtime = SimpleNamespace(store=store)
    emitted: list[tuple[str, Any]] = []

    async def emit(name: str, payload: Any) -> None:
        emitted.append((name, payload))

    calls: list[tuple[str, dict[str, Any]]] = []
    verdict = {"approved": True}

    async def approval_handler(method: str, params: Any) -> bool:
        calls.append((method, dict(params)))
        return bool(verdict["approved"])

    first = await run_external_turn(
        runtime=runtime,
        log=log,
        agent_id="codex",
        executable=launcher,
        prompt="needapproval",
        emit=emit,
        handle=ExternalRunHandle("codex"),
        workdir=tmp_path,
        timeout_s=20,
        approval_handler=approval_handler,
    )
    assert str(first.reason) == "completed" and first.text == "你好"
    assert len(calls) == 1 and calls[0][0] == "item/commandExecution/requestApproval"
    assert calls[0][1]["command"] == "echo hi"

    # 有处理器时接审批：线程/回合策略切到 on-request，批准回 accept。
    entries = _log_entries(as_log)
    thread_start = next(e for e in entries if e.get("method") == "thread/start")
    assert thread_start["params"]["approvalPolicy"] == "on-request"
    turns = [e for e in entries if e.get("method") == "turn/start"]
    assert turns[0]["params"]["approvalPolicy"] == "on-request"
    replies = [e["server_reply"] for e in entries if e.get("server_reply")]
    assert replies[0] == {"id": 99, "result": {"decision": "accept"}}

    # 续聊 + 拒绝：resume 也保持 on-request，回 decline。
    verdict["approved"] = False
    second = await run_external_turn(
        runtime=runtime,
        log=log,
        agent_id="codex",
        executable=launcher,
        prompt="needapproval",
        emit=emit,
        handle=ExternalRunHandle("codex"),
        workdir=tmp_path,
        timeout_s=20,
        approval_handler=approval_handler,
    )
    assert str(second.reason) == "completed"
    assert len(calls) == 2
    entries = _log_entries(as_log)
    resume = next(e for e in entries if e.get("method") == "thread/resume")
    assert resume["params"]["approvalPolicy"] == "on-request"
    replies = [e["server_reply"] for e in entries if e.get("server_reply")]
    assert replies[1] == {"id": 100, "result": {"decision": "decline"}}
    notices = [payload.text for name, payload in emitted if name == "agent/notice"]
    assert any("已被用户拒绝" in text for text in notices)


async def test_codex_appserver_runner_cancel_interrupts_without_killing_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_pool: None
) -> None:
    launcher = _fake_app_server(tmp_path)
    as_log = tmp_path / "as.jsonl"
    monkeypatch.setenv("UA_FAKE_AS_LOG", str(as_log))
    monkeypatch.setenv("UA_CODEX_APPSERVER", "1")
    log, store = await _new_codex_log(tmp_path)
    runtime = SimpleNamespace(store=store)
    seen: list[str] = []

    async def emit(name: str, _payload: Any) -> None:
        seen.append(name)

    handle = ExternalRunHandle("codex")
    task = asyncio.create_task(
        run_external_turn(
            runtime=runtime,
            log=log,
            agent_id="codex",
            executable=launcher,
            prompt="slow",
            emit=emit,
            handle=handle,
            workdir=tmp_path,
            timeout_s=20,
        )
    )
    for _ in range(250):
        if "agent/chunk" in seen:
            break
        await asyncio.sleep(0.02)
    assert "agent/chunk" in seen
    handle.cancel(reason="test cancel")
    cancelled = await asyncio.wait_for(task, timeout=15)
    assert str(cancelled.reason) == "aborted"
    assert cancelled.interrupted is True
    assert cancelled.cancel_cause == "user"
    assert cancelled.partial is True and cancelled.text == "慢"

    entries = _log_entries(as_log)
    interrupt = next(e for e in entries if e.get("method") == "turn/interrupt")
    assert interrupt["params"]["threadId"] == "th-1"
    assert interrupt["params"]["turnId"] == "tu-1"

    # 取消只中断回合，不杀共享进程；下一轮仍在同一进程、同一线程上继续。
    follow = await run_external_turn(
        runtime=runtime,
        log=log,
        agent_id="codex",
        executable=launcher,
        prompt="hi",
        emit=emit,
        handle=ExternalRunHandle("codex"),
        workdir=tmp_path,
        timeout_s=20,
    )
    assert str(follow.reason) == "completed" and follow.text == "你好"
    entries = _log_entries(as_log)
    assert len([e for e in entries if e.get("boot")]) == 1
    assert any(e.get("method") == "thread/resume" for e in entries)


async def test_codex_appserver_runner_failure_crash_timeout_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_pool: None
) -> None:
    launcher = _fake_app_server(tmp_path)
    as_log = tmp_path / "as.jsonl"
    monkeypatch.setenv("UA_FAKE_AS_LOG", str(as_log))
    monkeypatch.setenv("UA_CODEX_APPSERVER", "1")
    log, store = await _new_codex_log(tmp_path)
    runtime = SimpleNamespace(store=store)

    async def run(prompt: str, *, timeout_s: float = 20) -> Any:
        return await run_external_turn(
            runtime=runtime,
            log=log,
            agent_id="codex",
            executable=launcher,
            prompt=prompt,
            emit=_noop_emit,
            handle=ExternalRunHandle("codex"),
            workdir=tmp_path,
            timeout_s=timeout_s,
        )

    # turn/failed：报错带出原因，半截文本标记为未完成。
    failed = await run("fail")
    assert str(failed.reason) == "error"
    assert failed.error and failed.error["code"] == "EXTERNAL_AGENT_FAILED"
    assert "boom" in failed.error["message"]
    assert failed.text == "半截" and failed.partial is True

    # 进程崩溃：本轮明确报意外退出；下一次自动重建进程，还能继续。
    crashed = await run("crash")
    assert str(crashed.reason) == "error"
    assert crashed.error and crashed.error["code"] == "EXTERNAL_AGENT_FAILED"
    assert "意外退出" in crashed.error["message"]
    recovered = await run("hi")
    assert str(recovered.reason) == "completed" and recovered.text == "你好"
    boot_count = len([e for e in _log_entries(as_log) if e.get("boot")])
    assert boot_count == 2

    # 超时：对 app-server 发 turn/interrupt（而不是杀进程），并报 EXTERNAL_AGENT_TIMEOUT。
    timed = await run("slow", timeout_s=0.6)
    assert str(timed.reason) == "error"
    assert timed.error and timed.error["code"] == "EXTERNAL_AGENT_TIMEOUT"
    entries = _log_entries(as_log)
    assert "turn/interrupt" in [e.get("method") for e in entries]
    # 超时同样不杀共享进程。
    again = await run("hi")
    assert str(again.reason) == "completed"
    assert len([e for e in _log_entries(as_log) if e.get("boot")]) == boot_count


async def test_codex_runner_falls_back_to_exec_when_appserver_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_pool: None
) -> None:
    launcher = _launcher(tmp_path, "fake_codex_exec", _FAKE_CODEX_EXEC)
    cli_log = tmp_path / "exec.jsonl"
    as_log = tmp_path / "as.jsonl"
    monkeypatch.setenv("UA_CODEX_APPSERVER", "0")
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(cli_log))
    monkeypatch.setenv("UA_FAKE_AS_LOG", str(as_log))
    log, store = await _new_codex_log(tmp_path)

    result = await run_external_turn(
        runtime=SimpleNamespace(store=store),
        log=log,
        agent_id="codex",
        executable=launcher,
        prompt="hello",
        emit=_noop_emit,
        handle=ExternalRunHandle("codex"),
        workdir=tmp_path,
        timeout_s=20,
    )
    assert str(result.reason) == "completed"
    assert result.text == "兜底回答"
    assert result.usage.input_tokens == 4 and result.usage.output_tokens == 2
    assert _log_entries(as_log) == []
    invocations = _log_entries(cli_log)
    assert len(invocations) == 1
    assert invocations[0][:4] == ["exec", "--json", "--sandbox", "read-only"]
    assert "hello" in invocations[0]


async def test_codex_runner_falls_back_to_exec_when_appserver_start_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_pool: None
) -> None:
    launcher = _launcher(tmp_path, "fake_codex_fallback", _FAKE_FALLBACK_CODEX)
    cli_log = tmp_path / "fallback.jsonl"
    monkeypatch.setenv("UA_CODEX_APPSERVER", "1")
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(cli_log))
    log, store = await _new_codex_log(tmp_path)

    result = await run_external_turn(
        runtime=SimpleNamespace(store=store),
        log=log,
        agent_id="codex",
        executable=launcher,
        prompt="hello",
        emit=_noop_emit,
        handle=ExternalRunHandle("codex"),
        workdir=tmp_path,
        timeout_s=20,
    )
    assert str(result.reason) == "completed"
    assert result.text == "回退回答"
    assert result.usage.input_tokens == 1
    meta = await store.read_meta(log.session_id)
    assert meta.agent_thread == "exec-th-fallback"
