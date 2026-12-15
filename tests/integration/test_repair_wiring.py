"""Repair 的生产接线：谁能修、什么时候修、修完不许顺手重试。

四条边界，每条都对应一个真实会出事的场景：

1. **只读路径不许修**：`GET /sessions/{id}` 看一眼就把日志改了，是最难解释的行为。
2. **只在确认无活动写入者之后修**：修复是追加事件；有别的写入者时追加，等于往事件流
   里塞重复 seq，整个会话从此读不出来。
3. **幂等**：修过的日志再修一次不产生任何事件（否则每次打开都会长几条）。
4. **不重试**：`TOOL_OUTCOME_UNKNOWN` 意味着可能已经产生副作用。修日志只补一条
   "结果不明"的结论，绝不重新执行工具——重试一个可能已经扣过款的请求是另一种事故。
"""

from __future__ import annotations

import asyncio
import sys
import textwrap
from datetime import UTC, datetime
from pathlib import Path

from fakes.fake_llm import FakeLlm
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.repair import (
    TOOL_NOT_STARTED,
    TOOL_OUTCOME_UNKNOWN,
)
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import SessionId
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

START = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=PermissionMode.ALLOW,
    )


async def _runtime(tmp_path: Path) -> Runtime:
    # 这些用例不跑 turn，但 `Runtime.create` 要求一个 LLM 装配；缺 key 会抛 ConfigError。
    registry = LlmRegistry()
    registry.register(
        FakeLlm([]), name="fake", make_default=ModelSelection(provider="fake", model="m")
    )
    return await Runtime.create(_settings(tmp_path), llm=registry)


async def _half_open(*, start_tool: bool, tmp_path: Path) -> SessionId:
    """造一个"进程在 turn 中途被杀"的现场，然后把它从内存里丢掉。

    写到 Runtime 自己那个 store 目录下（`data_dir/sessions`），否则 resume 读不到。
    """
    clock = FrozenClock(start=START)
    store = JsonlStore(_settings(tmp_path).session_dir)
    sid = SessionId("s_crash_0001")
    log = await SessionLog.create(store, clock, session_id=sid, title="crash")
    log.user_message("跑个工具")
    log.turn_start(1)
    log.step_start(1, 1)
    log.tool_call("call_1", "echo", {"text": "x"}, turn=1, step=1)
    if start_tool:
        log.tool_start("call_1", turn=1, step=1)
    await log.flush(durable=True)
    return sid


def _codes(log: SessionLog) -> list[str]:
    out: list[str] = []
    for event in log.events:
        if event.type is SessionEventType.TOOL_RESULT:
            code = event.data.get("code")
            if isinstance(code, str):
                out.append(code)
    return out


async def test_read_only_open_does_not_touch_a_half_open_log(tmp_path: Path) -> None:
    """`open_session` 是只读路径：它连一条事件都不许追加。"""
    runtime = await _runtime(tmp_path)
    try:
        sid = await _half_open(start_tool=True, tmp_path=tmp_path)
        before = len((await runtime.open_session(str(sid))).events)

        for _ in range(3):
            await runtime.open_session(str(sid))

        after = len((await runtime.open_session(str(sid))).events)
        assert after == before, "看一眼不许改日志"
    finally:
        await runtime.close()


async def test_resume_repairs_and_is_idempotent(tmp_path: Path) -> None:
    """生产恢复路径修一次就够，再修不产生事件。"""
    runtime = await _runtime(tmp_path)
    try:
        sid = await _half_open(start_tool=True, tmp_path=tmp_path)

        log = await runtime.resume_session(str(sid))
        assert _codes(log) == [TOOL_OUTCOME_UNKNOWN]
        assert log.events[-1].type is SessionEventType.TURN_END
        assert log.events[-1].data["reason"] == str(TurnEndReason.INTERRUPTED)

        second = await runtime.resume_session(str(sid))
        assert len(second.events) == len(log.events), "幂等：第二次不该再追加"
    finally:
        await runtime.close()


async def test_not_started_tool_is_reported_as_safe(tmp_path: Path) -> None:
    """没有 `tool/start` 就是"肯定没跑"，错误码必须区分得出来。

    两个码混成一个，模型就只能猜"要不要重试"，而猜错的代价是重复执行。
    """
    runtime = await _runtime(tmp_path)
    try:
        sid = await _half_open(start_tool=False, tmp_path=tmp_path)
        log = await runtime.resume_session(str(sid))
        assert _codes(log) == [TOOL_NOT_STARTED]
    finally:
        await runtime.close()


async def test_repair_never_retries_the_tool(tmp_path: Path) -> None:
    """修复不重新执行工具：`tool/call` 与 `tool/start` 的数量一条都不许多。"""
    runtime = await _runtime(tmp_path)
    try:
        sid = await _half_open(start_tool=True, tmp_path=tmp_path)
        before = await runtime.open_session(str(sid))
        starts_before = sum(
            1 for e in before.events if e.type is SessionEventType.TOOL_START
        )

        log = await runtime.resume_session(str(sid))

        starts_after = sum(1 for e in log.events if e.type is SessionEventType.TOOL_START)
        calls_after = sum(1 for e in log.events if e.type is SessionEventType.TOOL_CALL)
        assert starts_after == starts_before, "不许为了补结果而重新 dispatch"
        assert calls_after == 1, "不许补造新的工具调用"
    finally:
        await runtime.close()


CHILD = textwrap.dedent(
    """
    import asyncio, os, sys
    from pathlib import Path
    from universal_agent.agent.context.session.log import SessionLog
    from universal_agent.agent.context.session.store import JsonlStore
    from universal_agent.agent.kernel.types.clock import SystemClock
    from universal_agent.agent.kernel.types.ids import SessionId

    async def main() -> None:
        store = JsonlStore(Path(sys.argv[1]))
        log = await SessionLog.create(
            store, SystemClock(), session_id=SessionId(sys.argv[2]), title="crash"
        )
        log.user_message("跑个工具")
        log.turn_start(1)
        log.step_start(1, 1)
        log.tool_call("call_1", "echo", {"text": "x"}, turn=1, step=1)
        log.tool_start("call_1", turn=1, step=1)
        await log.flush(durable=True)
        # 真实的"进程被杀"：不做任何收尾（Windows 没有 SIGKILL，os._exit 行为等价）。
        os._exit(137)

    asyncio.run(main())
    """
)


async def test_real_subprocess_crash_is_recoverable(tmp_path: Path) -> None:
    """真实子进程在 turn 中途异常退出，父进程按生产路径把它修成可继续的会话。

    这条测试不模拟"崩溃后应该长什么样"（那是 `test_recovery.py` 的事），而是真的
    让另一个进程写完磁盘后立刻死掉——包含 flush 的时序、文件尾部完整性与重新加载。
    """
    runs = tmp_path / "runs"
    script = tmp_path / "crash.py"
    script.write_text(CHILD, encoding="utf-8")
    sid = "s_subproc_0001"

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(script),
        str(runs),
        sid,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    assert proc.returncode != 0, f"子进程应当异常退出，实际 {proc.returncode}: {out} {err}"

    # 父进程完全不共享内存，只有磁盘上的日志。
    store = JsonlStore(runs)
    clock = FrozenClock(start=START)
    raw = await SessionLog.load(store, clock, SessionId(sid))
    assert raw.events[-1].type is SessionEventType.TOOL_START, "现场应当是半开的"
    assert not any(e.type is SessionEventType.TURN_END for e in raw.events)

    from universal_agent.agent.context.session.repair import repair

    repaired = await repair(raw)
    assert [e.type for e in repaired] == [
        SessionEventType.TOOL_RESULT,
        SessionEventType.STEP_END,
        SessionEventType.TURN_END,
    ]
    assert _codes(raw) == [TOOL_OUTCOME_UNKNOWN]

    # 再从磁盘读一遍：修复已经落盘，不是只改了内存。
    reloaded = await SessionLog.load(store, clock, SessionId(sid))
    assert reloaded.events[-1].type is SessionEventType.TURN_END
    assert _codes(reloaded) == [TOOL_OUTCOME_UNKNOWN]
