"""外部智能体单聊适配器与执行器（Agent Hub M1）单测。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from universal_agent.agenthub import adapters
from universal_agent.agenthub.adapters import (
    ClaudeAdapter,
    ClaudeStreamParser,
    CliFinished,
    CliMessageDone,
    CliReasoning,
    CliText,
    CliThread,
    CliToolEnd,
    CliToolStart,
    CliUsage,
    CodexAdapter,
    CodexExecParser,
)
from universal_agent.agenthub.runner import ExternalRunHandle, _redact, run_external_turn
from universal_agent.kernel.clock import FrozenClock
from universal_agent.kernel.ids import new_session_id
from universal_agent.session.events import SessionEventType, TurnEndReason
from universal_agent.session.log import SessionLog
from universal_agent.session.store import JsonlStore


def _lines(*objects: dict[str, Any]) -> list[str]:
    return [json.dumps(obj, ensure_ascii=False) for obj in objects]


# —— Claude Code 解析 ——


def test_claude_parser_streams_deltas_tools_and_usage() -> None:
    parser = ClaudeStreamParser()
    events: list[Any] = []
    for line in _lines(
        {"type": "system", "subtype": "init", "session_id": "sess-1"},
        {
            "type": "stream_event",
            "session_id": "sess-1",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "你好"},
            },
        },
        {
            "type": "stream_event",
            "session_id": "sess-1",
            "event": {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "thinking_delta", "thinking": "先想想"},
            },
        },
        {
            "type": "assistant",
            "session_id": "sess-1",
            "message": {"id": "msg_1", "content": [{"type": "text", "text": "你好"}]},
        },
        # 同一条消息重复上报：不重复发文本。
        {
            "type": "assistant",
            "session_id": "sess-1",
            "message": {"id": "msg_1", "content": [{"type": "text", "text": "你好"}]},
        },
        {
            "type": "assistant",
            "session_id": "sess-1",
            "message": {
                "id": "msg_2",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Bash",
                        "input": {"command": "echo hi"},
                    }
                ],
            },
        },
        {
            "type": "user",
            "session_id": "sess-1",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "content": [{"type": "text", "text": "hi\n"}],
                    }
                ]
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": "sess-1",
            "result": "ok",
            "usage": {
                "input_tokens": 12,
                "output_tokens": 5,
                "cache_read_input_tokens": 3,
                "cache_creation_input_tokens": 1,
            },
        },
    ):
        events.extend(parser.feed(line))

    threads = [e for e in events if isinstance(e, CliThread)]
    assert threads and threads[0].thread_id == "sess-1"
    # stream_event 已发过文本/思考，assistant 完整消息不再重复发。
    assert sum(isinstance(e, CliText) for e in events) == 1
    assert next(e for e in events if isinstance(e, CliText)) == CliText("你好")
    assert any(isinstance(e, CliReasoning) and e.text == "先想想" for e in events)
    assert sum(isinstance(e, CliMessageDone) for e in events) == 2
    starts = [e for e in events if isinstance(e, CliToolStart)]
    assert len(starts) == 1 and starts[0].call_id == "toolu_1"
    assert starts[0].name == "Bash" and starts[0].arguments == {"command": "echo hi"}
    ends = [e for e in events if isinstance(e, CliToolEnd)]
    assert len(ends) == 1 and ends[0].call_id == "toolu_1" and ends[0].ok is True
    assert "hi" in ends[0].output
    usage = next(e for e in events if isinstance(e, CliUsage))
    assert (usage.input_tokens, usage.output_tokens) == (12, 5)
    assert (usage.cache_read_tokens, usage.cache_write_tokens) == (3, 1)
    finished = next(e for e in events if isinstance(e, CliFinished))
    assert finished.ok is True and finished.error is None


def test_claude_parser_falls_back_to_complete_messages_and_reports_errors() -> None:
    parser = ClaudeStreamParser()
    events: list[Any] = []
    for line in _lines(
        {
            "type": "assistant",
            "session_id": "s",
            "message": {"id": "m1", "content": [{"type": "text", "text": "整段回答"}]},
        },
        {"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "boom"},
    ):
        events.extend(parser.feed(line))
    assert CliText("整段回答") in events
    finished = events[-1]
    assert isinstance(finished, CliFinished)
    assert finished.ok is False and finished.error == "boom"


def test_claude_parser_tolerates_noise_and_bad_json() -> None:
    parser = ClaudeStreamParser()
    assert parser.feed("") == []
    assert parser.feed("not json at all") == []
    assert parser.feed("[1, 2, 3]") == []
    assert parser.feed("warning: {broken") == []
    assert parser.feed('log prefix {"type":"result","subtype":"success"}')[-1] == CliFinished(
        ok=True
    )


def test_claude_build_command_and_long_prompt_stdin() -> None:
    adapter = ClaudeAdapter()
    argv, stdin_text = adapter.build_command("/bin/claude", "hello")
    assert argv[:3] == ["/bin/claude", "-p", "hello"]
    assert "--output-format" in argv and "stream-json" in argv
    assert "--verbose" in argv and "--include-partial-messages" in argv
    assert "--resume" not in argv
    assert stdin_text is None

    argv, stdin_text = adapter.build_command("/bin/claude", "next", thread_id="sess-1")
    assert argv[-2:] == ["--resume", "sess-1"]
    assert stdin_text is None

    long_prompt = "x" * 6001
    argv, stdin_text = adapter.build_command("/bin/claude", long_prompt)
    assert argv[:2] == ["/bin/claude", "-p"]
    assert long_prompt not in argv
    assert stdin_text == long_prompt


# —— Codex 解析 ——


def test_codex_parser_handles_thread_items_and_usage() -> None:
    parser = CodexExecParser()
    events: list[Any] = []
    for line in _lines(
        {"type": "thread.started", "thread_id": "th-1"},
        {"type": "turn.started"},
        {
            "type": "item.started",
            "item": {
                "id": "item_1",
                "type": "command_execution",
                "command": "ls -la",
                "status": "in_progress",
            },
        },
        {
            "type": "item.completed",
            "item": {
                "id": "item_1",
                "type": "command_execution",
                "command": "ls -la",
                "aggregated_output": "a.txt\n",
                "exit_code": 0,
                "status": "completed",
            },
        },
        {
            "type": "item.completed",
            "item": {"id": "item_2", "type": "agent_message", "text": "做完了"},
        },
        {
            "type": "item.completed",
            "item": {"id": "item_3", "type": "reasoning", "text": "先检查目录"},
        },
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 20, "output_tokens": 7, "cached_input_tokens": 4},
        },
    ):
        events.extend(parser.feed(line))

    assert events[0] == CliThread("th-1")
    starts = [e for e in events if isinstance(e, CliToolStart)]
    assert len(starts) == 1
    assert starts[0].call_id == "item_1"
    assert starts[0].name == "shell"
    assert starts[0].arguments == {"command": "ls -la"}
    ends = [e for e in events if isinstance(e, CliToolEnd)]
    assert len(ends) == 1 and ends[0].call_id == "item_1"
    assert ends[0].ok is True and "a.txt" in ends[0].output
    assert CliText("做完了") in events
    assert any(isinstance(e, CliReasoning) and e.text == "先检查目录" for e in events)
    assert sum(isinstance(e, CliMessageDone) for e in events) == 1
    usage = next(e for e in events if isinstance(e, CliUsage))
    assert (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens) == (20, 7, 4)
    assert next(e for e in events if isinstance(e, CliFinished)).ok is True


def test_codex_parser_failed_command_and_turn_errors() -> None:
    parser = CodexExecParser()
    events: list[Any] = []
    for line in _lines(
        {
            "type": "item.completed",
            "item": {
                "id": "item_1",
                "type": "command_execution",
                "command": "false",
                "aggregated_output": "failed",
                "exit_code": 1,
                "status": "completed",
            },
        },
        {"type": "turn.failed", "error": {"message": "quota exceeded"}},
    ):
        events.extend(parser.feed(line))
    # 没有 item.started 时自动补一条工具调用，保证日志与界面成对。
    assert any(isinstance(e, CliToolStart) for e in events)
    end = next(e for e in events if isinstance(e, CliToolEnd))
    assert end.ok is False and end.output == "failed"
    finished = next(e for e in events if isinstance(e, CliFinished))
    assert finished.ok is False and "quota" in (finished.error or "")


def test_codex_parser_extra_tool_kinds_and_error_event() -> None:
    parser = CodexExecParser()
    events: list[Any] = []
    for line in _lines(
        {
            "type": "item.completed",
            "item": {
                "id": "f1",
                "type": "file_change",
                "status": "completed",
                "changes": [{"kind": "update", "path": "a.py"}],
            },
        },
        {
            "type": "item.completed",
            "item": {
                "id": "m1",
                "type": "mcp_tool_call",
                "server": "docs",
                "tool": "search",
                "arguments": {"q": "x"},
                "result": "found",
            },
        },
        {
            "type": "item.completed",
            "item": {"id": "w1", "type": "web_search", "query": "weather"},
        },
        {"type": "error", "message": "rate limited"},
    ):
        events.extend(parser.feed(line))
    starts = {e.call_id: e for e in events if isinstance(e, CliToolStart)}
    assert starts["f1"].name == "apply_patch"
    assert starts["m1"].name == "docs.search"
    assert starts["m1"].arguments == {"q": "x"}
    assert starts["w1"].name == "web_search"
    ends = {e.call_id: e for e in events if isinstance(e, CliToolEnd)}
    assert all(e.ok for e in ends.values())
    assert "update a.py" in ends["f1"].output
    assert ends["m1"].output == "found"
    assert any(isinstance(e, CliFinished) and not e.ok for e in events)


def test_codex_build_command_read_only_resume_and_stdin() -> None:
    adapter = CodexAdapter()
    argv, stdin_text = adapter.build_command("/bin/codex", "hello")
    assert argv[:5] == ["/bin/codex", "exec", "--json", "--sandbox", "read-only"]
    assert argv[-1] == "hello" and stdin_text is None

    argv, stdin_text = adapter.build_command("/bin/codex", "next", thread_id="th-1")
    assert argv[:5] == ["/bin/codex", "exec", "resume", "--json", "th-1"]
    assert argv[-1] == "next" and stdin_text is None

    long_prompt = "y" * 6001
    argv, stdin_text = adapter.build_command("/bin/codex", long_prompt)
    assert argv[-1] == "-" and long_prompt not in argv
    assert stdin_text == long_prompt
    argv, stdin_text = adapter.build_command("/bin/codex", long_prompt, thread_id="th-1")
    assert argv[-1] == "-" and stdin_text == long_prompt


def test_adapter_registry_and_redaction() -> None:
    assert adapters.resolve_adapter("claude-code") is not None
    assert adapters.resolve_adapter("codex") is not None
    assert adapters.resolve_adapter("gemini-cli") is None
    assert adapters.is_chat_supported("codex") is True
    assert adapters.is_chat_supported("hermes") is False
    cleaned = _redact("token sk-abcdefghijklmnop and Bearer abcdefghijklmnop api_key=secret123")
    assert "sk-abcdefghijklmnop" not in cleaned
    assert "abcdefghijklmnop" not in cleaned
    assert "secret123" not in cleaned


# —— 执行器 ——

_FAKE_CLI = r"""
import json
import os
import sys
import time

args = sys.argv[1:]
log_path = os.environ.get("UA_FAKE_CLI_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args, ensure_ascii=False) + "\n")

prompt = ""
if "-p" in args:
    idx = args.index("-p")
    if idx + 1 < len(args) and not args[idx + 1].startswith("--"):
        prompt = args[idx + 1]
    else:
        prompt = sys.stdin.read()
elif args and args[-1] == "-":
    prompt = sys.stdin.read()


def out(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


if prompt == "slow":
    out({"type": "system", "subtype": "init", "session_id": "sess-slow"})
    out({
        "type": "stream_event",
        "session_id": "sess-slow",
        "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "半句"}},
    })
    time.sleep(1.2)
    sys.exit(0)

if prompt == "fail":
    out({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "boom"})
    sys.exit(1)

if "--resume" in args:
    sid = args[args.index("--resume") + 1]
else:
    sid = "sess-1"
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
    "message": {
        "content": [
            {"type": "tool_result", "tool_use_id": f"toolu_{sid}", "content": "hi\n"}
        ]
    },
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


def _fake_cli(tmp_path: Path) -> str:
    """生成跨平台假 CLI 启动器（Windows 用 .cmd，POSIX 用可执行 sh 脚本）。"""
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


async def _new_log(tmp_path: Path) -> tuple[SessionLog, JsonlStore]:
    store = JsonlStore(tmp_path / "sessions")
    clock = FrozenClock(datetime(2026, 12, 28, 12, 0, tzinfo=UTC))
    log = await SessionLog.create(
        store, clock, session_id=new_session_id(), cwd=str(tmp_path), agent_id="claude-code"
    )
    return log, store


async def test_claude_adapter_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _fake_cli(tmp_path)
    log, store = await _new_log(tmp_path)
    runtime = SimpleNamespace(store=store)
    emitted: list[tuple[str, Any]] = []

    async def emit(name: str, payload: Any) -> None:
        emitted.append((name, payload))

    handle = ExternalRunHandle("claude-code")
    result = await run_external_turn(
        runtime=runtime,
        log=log,
        agent_id="claude-code",
        executable=executable,
        prompt="hi",
        emit=emit,
        handle=handle,
        workdir=tmp_path,
        timeout_s=20,
    )
    assert str(result.reason) == TurnEndReason.COMPLETED.value
    assert result.text == "你好完成了"
    assert result.usage.input_tokens == 12 and result.usage.output_tokens == 5
    assert result.error is None and result.partial is False

    names = [name for name, _ in emitted]
    assert names[0] == "agent/turn-start"
    assert "agent/chunk" in names and "agent/assistant" in names
    assert names.count("agent/chunk") == 2  # 两段文本增量（"你好" / "完成了"）
    assert names.count("agent/assistant") == 2
    assert names.count("agent/tool-start") == 1 and names.count("agent/tool-finish") == 1
    assert names[-1] == "agent/turn-end"
    finish_payload = emitted[-1][1]
    assert str(finish_payload.reason) == TurnEndReason.COMPLETED.value

    # 线程 id 写回会话元数据，供下一轮续聊。
    meta = await store.read_meta(log.session_id)
    assert meta.agent_thread == "sess-1"
    # 事件落盘可回看：assistant/message、tool/call、tool/result、turn/end。
    events = await store.load(log.session_id)
    types = [str(event.type) for event in events]
    for expected in (
        SessionEventType.USER_MESSAGE.value,
        SessionEventType.TURN_START.value,
        SessionEventType.ASSISTANT_MESSAGE.value,
        SessionEventType.TOOL_CALL.value,
        SessionEventType.TOOL_RESULT.value,
        SessionEventType.STEP_END.value,
        SessionEventType.TURN_END.value,
    ):
        assert expected in types, types
    end = next(e for e in events if str(e.type) == SessionEventType.TURN_END.value)
    assert end.data["reason"] == TurnEndReason.COMPLETED.value
    assert end.data["usage"]["output_tokens"] == 5


async def test_external_turn_resume_and_failure_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _fake_cli(tmp_path)
    cli_log = tmp_path / "cli.jsonl"
    monkeypatch.setenv("UA_FAKE_CLI_LOG", str(cli_log))
    log, store = await _new_log(tmp_path)
    runtime = SimpleNamespace(store=store)

    async def emit(_name: str, _payload: Any) -> None:
        return None

    # 第一轮：拿到线程 id。
    first = await run_external_turn(
        runtime=runtime,
        log=log,
        agent_id="claude-code",
        executable=executable,
        prompt="hi",
        emit=emit,
        handle=ExternalRunHandle("claude-code"),
        timeout_s=20,
    )
    assert str(first.reason) == "completed"
    # 第二轮：自动带 --resume <thread>。
    second = await run_external_turn(
        runtime=runtime,
        log=log,
        agent_id="claude-code",
        executable=executable,
        prompt="next",
        emit=emit,
        handle=ExternalRunHandle("claude-code"),
        timeout_s=20,
    )
    assert str(second.reason) == "completed"
    invocations = [json.loads(line) for line in cli_log.read_text(encoding="utf-8").splitlines()]
    assert "--resume" not in invocations[0]
    resume_at = invocations[1].index("--resume")
    assert invocations[1][resume_at + 1] == "sess-1"
    assert "next" in invocations[1]

    # 失败：CLI 报错 → ERROR + EXTERNAL_AGENT_FAILED。
    failed = await run_external_turn(
        runtime=runtime,
        log=log,
        agent_id="claude-code",
        executable=executable,
        prompt="fail",
        emit=emit,
        handle=ExternalRunHandle("claude-code"),
        timeout_s=20,
    )
    assert str(failed.reason) == TurnEndReason.ERROR.value
    assert failed.error and failed.error["code"] == "EXTERNAL_AGENT_FAILED"
    assert "boom" in str(failed.error["message"])

    # 取消：启动后置取消，结果应为 ABORTED（不把半截回答当完成）。
    handle = ExternalRunHandle("claude-code")
    seen: list[str] = []

    async def emit_capture(name: str, _payload: Any) -> None:
        seen.append(name)

    task = asyncio.create_task(
        run_external_turn(
            runtime=runtime,
            log=log,
            agent_id="claude-code",
            executable=executable,
            prompt="slow",
            emit=emit_capture,
            handle=handle,
            timeout_s=20,
        )
    )
    for _ in range(200):
        if "agent/chunk" in seen:
            break
        await asyncio.sleep(0.02)
    handle.cancel(reason="test cancel")
    cancelled = await asyncio.wait_for(task, timeout=10)
    assert str(cancelled.reason) == TurnEndReason.ABORTED.value
    assert cancelled.interrupted is True
    assert cancelled.cancel_cause == "user"


async def test_external_turn_timeout_and_spawn_failure(tmp_path: Path) -> None:
    executable = _fake_cli(tmp_path)
    log, store = await _new_log(tmp_path)
    runtime = SimpleNamespace(store=store)

    async def emit(_name: str, _payload: Any) -> None:
        return None

    timed = await run_external_turn(
        runtime=runtime,
        log=log,
        agent_id="claude-code",
        executable=executable,
        prompt="slow",
        emit=emit,
        handle=ExternalRunHandle("claude-code"),
        timeout_s=0.2,
    )
    assert str(timed.reason) == TurnEndReason.ERROR.value
    assert timed.error and timed.error["code"] == "EXTERNAL_AGENT_TIMEOUT"

    missing = await run_external_turn(
        runtime=runtime,
        log=log,
        agent_id="claude-code",
        executable=str(tmp_path / "no-such-cli-xyz"),
        prompt="hi",
        emit=emit,
        handle=ExternalRunHandle("claude-code"),
        timeout_s=5,
    )
    assert str(missing.reason) == TurnEndReason.ERROR.value
    assert missing.error and missing.error["code"] == "EXTERNAL_AGENT_SPAWN_FAILED"


async def test_external_turn_precancelled_does_not_spawn(tmp_path: Path) -> None:
    executable = _fake_cli(tmp_path)
    log, store = await _new_log(tmp_path)
    runtime = SimpleNamespace(store=store)

    async def emit(_name: str, _payload: Any) -> None:
        return None

    handle = ExternalRunHandle("claude-code")
    handle.cancel()
    result = await run_external_turn(
        runtime=runtime,
        log=log,
        agent_id="claude-code",
        executable=executable,
        prompt="hi",
        emit=emit,
        handle=handle,
        timeout_s=5,
    )
    assert str(result.reason) == TurnEndReason.ABORTED.value
    assert result.text == ""
