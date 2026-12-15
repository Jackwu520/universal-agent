"""重放守卫的生产接线：结果未知的副作用，重试必须获得明确批准。

真实现场是"上一次进程在 `tool/start` 之后、结果落盘之前死掉"，修复只补一条
`TOOL_OUTCOME_UNKNOWN`。之后不管模型怎么重试同一份参数：

- 只读工具不拦（没有副作用）；
- 换了参数的写操作不拦（不是同一个副作用）；
- 同参数的写操作：即使策略是 ALLOW，也必须降为 ASK；没有审批器就 fail-closed；
- 被拒绝的重试**不解除**守卫（否则第二次重试就被放行）；
- 经明确批准真的执行并拿到结果后，守卫才解除；
- 全部结论从事件流推导：跨进程/重启（新的 Runtime）同样生效。
"""

from __future__ import annotations

from pathlib import Path

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from fakes.product_kit import ScriptedApprover
from universal_agent.agent.context.session.events import SessionEventType
from universal_agent.agent.context.session.repair import (
    TOOL_OUTCOME_UNKNOWN,
    call_signature,
    uncertain_tool_calls,
)
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.goal import (
    AcceptanceCondition,
    AcceptanceKind,
    Goal,
    GoalAcceptance,
    GoalPhase,
)
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.bootstrap.persistent import (
    PersistentTaskDriver,
    RoundDisposition,
    RuntimeTaskHost,
)
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")
OUT_ARGS = {"path": "out.txt", "content": "x"}


def _settings(tmp_path: Path, *, permission: PermissionMode = PermissionMode.ALLOW) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=permission,
    )


async def _runtime(
    tmp_path: Path, script: list[object], *, permission: PermissionMode = PermissionMode.ALLOW
) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(_settings(tmp_path, permission=permission), llm=registry)
    return runtime, fake


async def _seed_half_open(
    tmp_path: Path,
    calls: list[tuple[str, str, dict[str, object], bool]],
    *,
    conditions: list[AcceptanceCondition] | None = None,
) -> str:
    """在磁盘上留一个"进程死在工具 dispatch 之后"的半开会话，带一个 active 目标。"""
    runtime, _ = await _runtime(tmp_path, [])
    try:
        log = await runtime.new_session(title="half-open")
        acceptance = (
            GoalAcceptance(conditions=conditions, source="test", version=1) if conditions else None
        )
        log.goal_change(
            Goal(
                id="g1",
                objective="写文件",
                phase=GoalPhase.ACTIVE,
                max_rounds=3,
                acceptance=acceptance,
            ),
            operation="create",
            turn=0,
            step=0,
        )
        log.user_message("处理文件")
        log.turn_start(1, task_id="g1", trigger="user")
        log.step_start(1, 1)
        for call_id, name, arguments, started in calls:
            log.tool_call(call_id, name, arguments, turn=1, step=1)
            if started:
                log.tool_start(call_id, turn=1, step=1)
        await log.flush(durable=True)
        return str(log.session_id)
    finally:
        await runtime.close()


def _codes(events: list) -> list[tuple[str, str | None]]:
    """(tool_call_id, code) 列表，只看 tool/result。"""
    out: list[tuple[str, str | None]] = []
    for event in events:
        if event.type is not SessionEventType.TOOL_RESULT:
            continue
        message = event.message()
        call_id = getattr(message, "tool_call_id", "")
        code = event.data.get("code")
        out.append((str(call_id), str(code) if code is not None else None))
    return out


async def _drive(tmp_path: Path, sid: str, script: list[object], *, approver=None):
    runtime, fake = await _runtime(tmp_path, script)
    try:
        host = RuntimeTaskHost(runtime, approver=approver)
        driver = PersistentTaskDriver(runtime, host, poll_interval_s=0.05)
        assert await driver.sweep_once() == [sid]
        report = (await driver.await_rounds())[sid]
        events = (await runtime.open_session(sid)).events
        return runtime, fake, report, events
    finally:
        await runtime.close()


async def test_unknown_side_effect_retry_is_denied_without_approver(tmp_path: Path) -> None:
    """ALLOW 档位也不能让同参数重试绕过审批；无审批器时 fail-closed 且不写文件。"""
    sid = await _seed_half_open(tmp_path, [("call_1", "write_file", OUT_ARGS, True)])

    # 新 Runtime（无任何内存状态）：只靠磁盘事件流。
    _, fake, report, events = await _drive(
        tmp_path,
        sid,
        [
            tool_stream([("call_2", "write_file", OUT_ARGS)]),
            text_stream("重试被拒"),
            text_stream("那算了"),
        ],
    )

    assert report.disposition is RoundDisposition.BLOCK
    assert report.detail is not None and "需要授权或权限被拒绝" in report.detail
    assert not (tmp_path / "out.txt").exists(), "不确定副作用未经批准不许重试"

    results = _codes(events)
    assert ("call_1", TOOL_OUTCOME_UNKNOWN) in results, "修复只补未知结论，不重新执行"
    assert ("call_2", str(ErrorCode.TOOL_DENIED)) in results

    # 续跑指令把"结果未知"明确交代给模型。
    driver_text = " ".join(
        str(e.data.get("message"))
        for e in events
        if e.type is SessionEventType.DEVELOPER_MESSAGE and e.data.get("source") == "driver"
    )
    assert "TOOL_OUTCOME_UNKNOWN" in driver_text
    assert "不要未经确认就重复执行" in driver_text

    # 被拒绝的重试不解除守卫：unknown 签名仍在。
    sig = call_signature("write_file", OUT_ARGS)
    assert uncertain_tool_calls(events).get(sig) == "write_file"
    assert fake.calls == 3


async def test_approved_retry_executes_once_then_guard_clears(tmp_path: Path) -> None:
    """同参数重试被强制询问审批；批准后真的执行；拿到结果后守卫解除，再次同参不重复询问。"""
    sid = await _seed_half_open(
        tmp_path,
        [("call_1", "write_file", OUT_ARGS, True)],
        conditions=[
            AcceptanceCondition(kind=AcceptanceKind.FILE_EQUALS, path="out.txt", value="x")
        ],
    )
    approver = ScriptedApprover(approved=True)

    _, fake, report, events = await _drive(
        tmp_path,
        sid,
        [
            tool_stream([("call_2", "write_file", OUT_ARGS)]),
            tool_stream([("call_3", "write_file", OUT_ARGS)]),
            tool_stream([("call_4", "update_goal", {"action": "complete", "revision": 2})]),
            text_stream("完成了"),
        ],
        approver=approver,
    )

    assert report.disposition is RoundDisposition.COMPLETE
    assert len(approver.requests) == 1, "只有第一次同参数重试需要批准"
    request = approver.requests[0]
    assert request.tool == "write_file"
    assert request.arguments == OUT_ARGS
    assert request.reason is not None and "TOOL_OUTCOME_UNKNOWN" in request.reason
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "x"
    assert uncertain_tool_calls(events) == {}
    assert fake.calls == 4


async def test_not_started_call_can_be_retried_without_approval(tmp_path: Path) -> None:
    """没有 `tool/start` 的旧调用肯定没跑（TOOL_NOT_STARTED），重试不需要审批。"""
    sid = await _seed_half_open(
        tmp_path,
        [("call_1", "write_file", OUT_ARGS, False)],
        conditions=[
            AcceptanceCondition(kind=AcceptanceKind.FILE_EQUALS, path="out.txt", value="x")
        ],
    )

    _, _, report, events = await _drive(
        tmp_path,
        sid,
        [
            tool_stream([("call_2", "write_file", OUT_ARGS)]),
            tool_stream([("call_3", "update_goal", {"action": "complete", "revision": 2})]),
            text_stream("完成了"),
        ],
    )

    assert report.disposition is RoundDisposition.COMPLETE
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "x"
    results = dict(_codes(events))
    assert results.get("call_2") != str(ErrorCode.TOOL_DENIED)
    assert uncertain_tool_calls(events) == {}


async def test_read_tools_and_new_arguments_are_not_blocked(tmp_path: Path) -> None:
    """只读工具没有副作用、换了参数就是另一次调用：两者都不受重放守卫影响。"""
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    sid = await _seed_half_open(
        tmp_path,
        [
            ("call_1", "write_file", {"path": "a.txt", "content": "x"}, True),
            ("call_2", "read_file", {"path": "notes.txt"}, True),
        ],
        conditions=[AcceptanceCondition(kind=AcceptanceKind.FILE_EQUALS, path="b.txt", value="y")],
    )

    _, _, report, events = await _drive(
        tmp_path,
        sid,
        [
            tool_stream([("call_3", "read_file", {"path": "notes.txt"})]),
            tool_stream([("call_4", "write_file", {"path": "b.txt", "content": "y"})]),
            tool_stream([("call_5", "update_goal", {"action": "complete", "revision": 2})]),
            text_stream("完成了"),
        ],
    )

    assert report.disposition is RoundDisposition.COMPLETE
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "y"
    assert not (tmp_path / "a.txt").exists()
    results = dict(_codes(events))
    assert results.get("call_3") != str(ErrorCode.TOOL_DENIED)
    assert results.get("call_4") != str(ErrorCode.TOOL_DENIED)
    # 旧的未知签名仍然在：b.txt 的成功不代表 a.txt 那一次有结论。
    old_sig = call_signature("write_file", {"path": "a.txt", "content": "x"})
    assert old_sig in uncertain_tool_calls(events)
