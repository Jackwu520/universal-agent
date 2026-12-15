"""重放守卫的纯逻辑：`call_signature` 与 `uncertain_tool_calls`。

这两个函数是"不确定副作用禁止盲目重复"的事实来源。测的是三条不变量：

1. 签名只由工具名 + 规范化参数决定（与 call_id、键顺序无关）；
2. "结果未知"只能来自修复事件写下的 `TOOL_OUTCOME_UNKNOWN`（有 `tool/start` 才算）；
3. 只有**明确已执行**（`execution=executed`）的结果才能解除未知；未执行、部分执行、
   执行结果未知以及无法区分的旧日志失败结果都不能自动解除守卫。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from universal_agent.agent.context.session.events import SessionEventType
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.repair import (
    TOOL_NOT_STARTED,
    TOOL_OUTCOME_UNKNOWN,
    call_signature,
    repair,
    uncertain_tool_calls,
)
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.intelligence.contracts.types import TextBlock, ToolResultMessage
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.execution import ToolExecution
from universal_agent.agent.kernel.types.ids import new_session_id


async def _new_log(tmp_path: Path) -> SessionLog:
    clock = FrozenClock(datetime(2026, 12, 3, 12, 0, tzinfo=UTC))
    store = JsonlStore(tmp_path / "sessions")
    return await SessionLog.create(store, clock, session_id=new_session_id(), cwd=str(tmp_path))


def _result(
    log: SessionLog,
    call_id: str,
    *,
    code: str | None = None,
    execution: ToolExecution | None = None,
) -> None:
    message = ToolResultMessage(
        tool_call_id=call_id,
        content=[TextBlock(text="done")],
        is_error=code is not None,
    )
    log.tool_result(message, code=code, execution=execution)


def test_signature_is_order_insensitive_and_tool_scoped() -> None:
    a = call_signature("write_file", {"path": "a.txt", "content": "x"})
    b = call_signature("write_file", {"content": "x", "path": "a.txt"})
    assert a == b
    assert a != call_signature("write_file", {"path": "b.txt", "content": "x"})
    assert a != call_signature("edit_file", {"path": "a.txt", "content": "x"})
    # 非 JSON 原生值不炸，退化成 repr。
    assert call_signature("t", {"x": {1, 2}}).startswith("t:")


async def test_raw_half_open_call_becomes_uncertain_only_after_repair(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    log.tool_call("c1", "write_file", {"path": "a.txt", "content": "x"}, turn=1, step=1)
    log.tool_start("c1", turn=1, step=1)
    assert uncertain_tool_calls(log.events) == {}, "没有结果记录前，未知判定只来自修复"

    await repair(log)
    sig = call_signature("write_file", {"path": "a.txt", "content": "x"})
    assert uncertain_tool_calls(log.events) == {sig: "write_file"}
    results = [e.data for e in log.events if e.type is SessionEventType.TOOL_RESULT]
    assert results[-1].get("execution") == str(ToolExecution.UNKNOWN)


async def test_not_started_call_is_never_uncertain(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    log.tool_call("c1", "read_file", {"path": "a.txt"}, turn=1, step=1)
    await repair(log)
    results = [e.data for e in log.events if e.type is SessionEventType.TOOL_RESULT]
    assert [r.get("code") for r in results] == [TOOL_NOT_STARTED]
    assert [r.get("execution") for r in results] == [str(ToolExecution.NOT_EXECUTED)]
    assert uncertain_tool_calls(log.events) == {}


async def test_actual_result_clears_unknown_for_same_signature(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    args = {"path": "a.txt", "content": "x"}
    log.tool_call("c1", "write_file", args, turn=1, step=1)
    log.tool_start("c1", turn=1, step=1)
    await repair(log)
    sig = call_signature("write_file", args)
    assert sig in uncertain_tool_calls(log.events)

    log.tool_call("c2", "write_file", args, turn=2, step=1)
    log.tool_start("c2", turn=2, step=1)
    _result(log, "c2", code=None)
    assert sig not in uncertain_tool_calls(log.events)


async def test_denied_and_invalid_retries_do_not_clear_unknown(tmp_path: Path) -> None:
    """被审批/参数校验挡下的重试没有执行工具，不能证明旧调用已结束。"""
    log = await _new_log(tmp_path)
    args = {"path": "a.txt", "content": "x"}
    log.tool_call("c1", "write_file", args, turn=1, step=1)
    log.tool_start("c1", turn=1, step=1)
    await repair(log)
    sig = call_signature("write_file", args)

    for call_id, code in (
        ("c2", str(ErrorCode.TOOL_DENIED)),
        ("c3", str(ErrorCode.TOOL_INVALID_ARGUMENTS)),
        ("c4", str(ErrorCode.TOOL_NOT_FOUND)),
        ("c5", TOOL_NOT_STARTED),
    ):
        log.tool_call(call_id, "write_file", args, turn=2, step=1)
        log.tool_start(call_id, turn=2, step=1)
        _result(log, call_id, code=code)
        assert uncertain_tool_calls(log.events).get(sig) == "write_file", code


async def test_executed_failure_result_clears_unknown(tmp_path: Path) -> None:
    """明确已执行的失败结果（工具正常返回了业务失败）算明确结果，解除未知。"""
    log = await _new_log(tmp_path)
    args = {"path": "a.txt", "content": "x"}
    log.tool_call("c1", "write_file", args, turn=1, step=1)
    log.tool_start("c1", turn=1, step=1)
    await repair(log)
    sig = call_signature("write_file", args)

    log.tool_call("c2", "write_file", args, turn=2, step=1)
    log.tool_start("c2", turn=2, step=1)
    _result(log, "c2", code=str(ErrorCode.TOOL_FAILED), execution=ToolExecution.EXECUTED)
    assert sig not in uncertain_tool_calls(log.events)


async def test_uncertain_execution_results_never_clear_unknown(tmp_path: Path) -> None:
    """未执行 / 部分执行 / 结果未知 / 旧日志无执行状态的失败，都不能自动解除守卫。"""
    args = {"path": "a.txt", "content": "x"}
    sig = call_signature("write_file", args)
    cases: tuple[tuple[str, str | None, ToolExecution | None], ...] = (
        ("partial", str(ErrorCode.TOOL_TIMEOUT), ToolExecution.PARTIAL),
        ("failed-partial", str(ErrorCode.TOOL_FAILED), ToolExecution.PARTIAL),
        ("not-executed", str(ErrorCode.TOOL_DENIED), ToolExecution.NOT_EXECUTED),
        ("unknown", TOOL_OUTCOME_UNKNOWN, ToolExecution.UNKNOWN),
        ("legacy-failed", str(ErrorCode.TOOL_FAILED), None),
        ("legacy-timeout", str(ErrorCode.TOOL_TIMEOUT), None),
    )
    for label, code, execution in cases:
        log = await _new_log(tmp_path / label)
        log.tool_call("c1", "write_file", args, turn=1, step=1)
        log.tool_start("c1", turn=1, step=1)
        await repair(log)
        log.tool_call("c2", "write_file", args, turn=2, step=1)
        log.tool_start("c2", turn=2, step=1)
        _result(log, "c2", code=code, execution=execution)
        assert sig in uncertain_tool_calls(log.events), label


async def test_different_arguments_do_not_clear_unknown(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    old = {"path": "a.txt", "content": "x"}
    log.tool_call("c1", "write_file", old, turn=1, step=1)
    log.tool_start("c1", turn=1, step=1)
    await repair(log)
    old_sig = call_signature("write_file", old)

    log.tool_call("c2", "write_file", {"path": "b.txt", "content": "y"}, turn=2, step=1)
    log.tool_start("c2", turn=2, step=1)
    _result(log, "c2", code=None)
    assert old_sig in uncertain_tool_calls(log.events)


async def test_unknown_after_success_is_marked_again(tmp_path: Path) -> None:
    log = await _new_log(tmp_path)
    args = {"path": "a.txt", "content": "x"}
    sig = call_signature("write_file", args)

    log.tool_call("c1", "write_file", args, turn=1, step=1)
    log.tool_start("c1", turn=1, step=1)
    _result(log, "c1", code=None)
    assert uncertain_tool_calls(log.events) == {}

    log.tool_call("c2", "write_file", args, turn=2, step=1)
    log.tool_start("c2", turn=2, step=1)
    log.tool_result(
        ToolResultMessage(tool_call_id="c2", content=[TextBlock(text="unknown")], is_error=True),
        code=TOOL_OUTCOME_UNKNOWN,
    )
    assert uncertain_tool_calls(log.events) == {sig: "write_file"}
