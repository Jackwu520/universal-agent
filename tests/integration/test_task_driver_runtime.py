"""持续任务驱动的装配测试：真的跑 Agent、真的写日志，验证"谁在驱动、什么时候停"。

纯判定规则在 `tests/unit/test_task_driver.py` 里穷举；这里只测装配是否把它们接对了：

- 目标完成后驱动发通知、轮次计数落盘、续跑指令作为 developer 消息（source=driver）留痕；
- 模型说"做完了"但没标记完成，收尾钩子先 NUDGE 再 STOP，由驱动落成明确阻塞原因；
- 目标被模型标记阻塞/用户取消/服务停止（disposed）分别落到 blocked/paused/保留 active；
- 轮次预算（max_rounds）封顶；
- 后台轮次不提升权限：ASK 无审批器 fail-closed，有审批器时按审批结果执行；
- 同一会话同一时刻只有一个执行者：宿主忙时返回 False，驱动器不重复启动同一会话。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from fakes.product_kit import ScriptedApprover
from universal_agent.agent.context.session.events import SessionEventType, TurnEndReason
from universal_agent.agent.context.session.goal import fold_goal
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.types.cancel import CancelCause
from universal_agent.agent.kernel.types.goal import (
    AcceptanceCondition,
    AcceptanceKind,
    Goal,
    GoalAcceptance,
    GoalPhase,
    VerificationState,
)
from universal_agent.agent.runtime.state.events import EVENT_NOTICE, NoticeRaised
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.bootstrap.persistent import (
    PersistentTaskDriver,
    RoundDisposition,
    RuntimeTaskHost,
)
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")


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


def _goal(
    *,
    max_rounds: int = 3,
    objective: str = "把报告写完",
    conditions: list[AcceptanceCondition] | None = None,
) -> Goal:
    acceptance = (
        GoalAcceptance(conditions=conditions, source="test", version=1) if conditions else None
    )
    return Goal(
        id="g1",
        objective=objective,
        phase=GoalPhase.ACTIVE,
        max_rounds=max_rounds,
        acceptance=acceptance,
    )


async def _runtime(
    tmp_path: Path,
    script: list[object],
    *,
    permission: PermissionMode = PermissionMode.ALLOW,
    delay: float = 0.0,
) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script, delay=delay)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(_settings(tmp_path, permission=permission), llm=registry)
    return runtime, fake


async def _seed_goal(
    runtime: Runtime,
    *,
    max_rounds: int = 3,
    objective: str = "把报告写完",
    conditions: list[AcceptanceCondition] | None = None,
) -> tuple[str, SessionLog]:
    log = await runtime.new_session(title="driver")
    log.goal_change(
        _goal(max_rounds=max_rounds, objective=objective, conditions=conditions),
        operation="create",
        turn=0,
        step=0,
    )
    await log.flush(durable=True)
    return str(log.session_id), log


def _watch_notices(runtime: Runtime) -> list[NoticeRaised]:
    seen: list[NoticeRaised] = []

    async def handler(payload: NoticeRaised) -> None:
        seen.append(payload)

    runtime.notice_bus.on(EVENT_NOTICE, handler)
    return seen


def _events_text(events: list) -> str:
    return json.dumps([event.data for event in events], ensure_ascii=False)


async def test_driver_completes_goal_and_notifies(tmp_path: Path) -> None:
    """一轮驱动里模型真的调工具做事、把目标标成 complete，驱动核验通过并发通知。"""
    (tmp_path / "notes.txt").write_text("hi", encoding="utf-8")
    runtime, fake = await _runtime(
        tmp_path,
        [
            tool_stream([("c0", "read_file", {"path": "notes.txt"})]),
            tool_stream([("c1", "update_goal", {"action": "complete", "revision": 2})]),
            text_stream("目标已经达成"),
        ],
    )
    try:
        sid, _ = await _seed_goal(
            runtime,
            conditions=[
                AcceptanceCondition(kind=AcceptanceKind.FILE_CONTAINS, path="notes.txt", value="hi")
            ],
        )
        notices = _watch_notices(runtime)
        host = RuntimeTaskHost(runtime)
        driver = PersistentTaskDriver(runtime, host, poll_interval_s=0.05)

        assert await driver.sweep_once() == [sid]
        reports = await driver.await_rounds()
        report = reports[sid]
        assert report.ran
        assert report.disposition is RoundDisposition.COMPLETE

        events = (await runtime.open_session(sid)).events
        goal = fold_goal(events)
        assert goal is not None
        assert goal.phase is GoalPhase.COMPLETE
        assert goal.rounds_started == 1
        # 核验结论持久化到目标上（不是只活在内存里的判定）
        assert goal.verification is not None
        assert goal.verification.state is VerificationState.VERIFIED

        # 续跑指令是 developer 消息（来源 driver），这一轮绑定在目标上。
        devs = [e for e in events if e.type is SessionEventType.DEVELOPER_MESSAGE]
        assert [e.data.get("source") for e in devs] == ["driver"]
        assert "第 1/3 轮" in _events_text(devs)
        turns = [e for e in events if e.type is SessionEventType.TURN_START]
        assert turns and turns[-1].data.get("task_id") == "g1"
        assert turns[-1].data.get("trigger") == "driver"

        assert len(notices) == 1
        assert notices[0].source == "task"
        assert "已完成" in notices[0].text
        # 没被 NUDGE 多打一次：目标在轮内已 complete，收尾钩子放行（read + complete + 收尾文本）。
        assert fake.calls == 3
    finally:
        await runtime.close()


async def test_model_claiming_done_without_completing_blocks_after_nudge(tmp_path: Path) -> None:
    """模型说"做完了"但没调用 update_goal complete：先 NUDGE 一次，再 STOP 并落成阻塞。"""
    runtime, fake = await _runtime(
        tmp_path,
        [text_stream("我做完了"), text_stream("真的做完了")],
    )
    try:
        sid, _ = await _seed_goal(runtime)
        notices = _watch_notices(runtime)
        host = RuntimeTaskHost(runtime)
        driver = PersistentTaskDriver(runtime, host, poll_interval_s=0.05)

        assert await driver.sweep_once() == [sid]
        report = (await driver.await_rounds())[sid]

        assert report.disposition is RoundDisposition.BLOCK
        assert report.detail is not None and "未标记完成" in report.detail
        goal = fold_goal((await runtime.open_session(sid)).events)
        assert goal is not None
        assert goal.phase is GoalPhase.BLOCKED
        assert goal.blocker is not None and "未标记完成" in goal.blocker
        assert any("阻塞" in notice.text for notice in notices)
        # 第一次被 NUDGE 后又给了一次机会。
        assert fake.calls == 2
        # 阻塞后不该再被驱动。
        assert await driver.sweep_once() == []
    finally:
        await runtime.close()


async def test_model_marking_goal_blocked_persists_reason(tmp_path: Path) -> None:
    """无法继续时由模型写 block + 外部原因，驱动把原因原样留给用户。"""
    runtime, _ = await _runtime(
        tmp_path,
        [
            tool_stream(
                [
                    (
                        "c1",
                        "update_goal",
                        {"action": "block", "reason": "缺少外部凭据", "revision": 2},
                    )
                ]
            ),
            text_stream("已标记阻塞"),
        ],
    )
    try:
        sid, _ = await _seed_goal(runtime)
        notices = _watch_notices(runtime)
        host = RuntimeTaskHost(runtime)
        driver = PersistentTaskDriver(runtime, host, poll_interval_s=0.05)

        assert await driver.sweep_once() == [sid]
        report = (await driver.await_rounds())[sid]

        assert report.disposition is RoundDisposition.WAIT_BLOCKED
        goal = fold_goal((await runtime.open_session(sid)).events)
        assert goal is not None
        assert goal.phase is GoalPhase.BLOCKED
        assert goal.blocker == "缺少外部凭据"
        assert any("缺少外部凭据" in notice.text for notice in notices)
        assert await driver.sweep_once() == []
    finally:
        await runtime.close()


async def test_user_cancel_pauses_goal_and_stops_round(tmp_path: Path) -> None:
    """用户取消正在跑的后台轮次 → 本轮 aborted/ user，目标落成 paused（不是静默丢失）。"""
    runtime, _ = await _runtime(
        tmp_path,
        [text_stream("想" * 400, chunk_size=1)],
        delay=0.05,
    )
    try:
        sid, _ = await _seed_goal(runtime)
        notices = _watch_notices(runtime)
        host = RuntimeTaskHost(runtime)
        driver = PersistentTaskDriver(runtime, host, poll_interval_s=0.05)

        assert await driver.sweep_once() == [sid]
        for _ in range(500):
            if sid in host.active_sessions:
                break
            await asyncio.sleep(0.005)
        assert sid in host.active_sessions
        assert host.cancel_active(sid, cause=CancelCause.USER, reason="用户取消") is True

        report = (await driver.await_rounds())[sid]
        assert report.disposition is RoundDisposition.PAUSE

        events = (await runtime.open_session(sid)).events
        goal = fold_goal(events)
        assert goal is not None
        assert goal.phase is GoalPhase.PAUSED
        ends = [e for e in events if e.type is SessionEventType.TURN_END]
        assert ends[-1].data.get("reason") == str(TurnEndReason.ABORTED)
        assert ends[-1].data.get("cancel_cause") == "user"
        assert any("暂停" in notice.text for notice in notices)
        assert await driver.sweep_once() == [], "暂停的目标不该被后台继续驱动"
    finally:
        await runtime.close()


async def test_stop_keeps_goal_active_and_restart_resumes_next_round(tmp_path: Path) -> None:
    """服务停止（disposed）不改变目标状态；新进程起来后从下一轮继续，且轮次计数连续。"""
    runtime, _ = await _runtime(
        tmp_path,
        [text_stream("慢" * 400, chunk_size=1)],
        delay=0.05,
    )
    sid = ""
    try:
        sid, _ = await _seed_goal(
            runtime,
            conditions=[AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="resume.txt")],
        )
        host = RuntimeTaskHost(runtime)
        driver = PersistentTaskDriver(runtime, host, poll_interval_s=0.05)
        assert await driver.sweep_once() == [sid]
        for _ in range(500):
            if sid in host.active_sessions:
                break
            await asyncio.sleep(0.005)
        assert sid in host.active_sessions

        await driver.stop()
        stopped = driver.reports[sid]
        assert stopped.disposition is RoundDisposition.NO_TRANSITION

        events = (await runtime.open_session(sid)).events
        goal = fold_goal(events)
        assert goal is not None
        assert goal.phase is GoalPhase.ACTIVE, "服务停止不是目标失败，必须保留 active"
        assert goal.rounds_started == 1, "已开始的轮次是既成事实，崩溃/停止后也要计数"
        ends = [e for e in events if e.type is SessionEventType.TURN_END]
        assert ends[-1].data.get("cancel_cause") == "disposed"
    finally:
        await runtime.close()

    # 新进程：只从磁盘恢复，没有任何内存状态。
    (tmp_path / "resume.txt").write_text("resume", encoding="utf-8")
    runtime2, _ = await _runtime(
        tmp_path,
        [
            tool_stream([("c0", "read_file", {"path": "resume.txt"})]),
            tool_stream([("c1", "update_goal", {"action": "complete", "revision": 3})]),
            text_stream("这次完成了"),
        ],
    )
    try:
        host2 = RuntimeTaskHost(runtime2)
        driver2 = PersistentTaskDriver(runtime2, host2, poll_interval_s=0.05)
        assert await driver2.sweep_once() == [sid]
        report = (await driver2.await_rounds())[sid]
        assert report.disposition is RoundDisposition.COMPLETE

        goal = fold_goal((await runtime2.open_session(sid)).events)
        assert goal is not None
        assert goal.phase is GoalPhase.COMPLETE
        assert goal.rounds_started == 2
    finally:
        await runtime2.close()


async def test_progress_continues_into_next_round_then_completes(tmp_path: Path) -> None:
    """第一轮有工具进展但没收尾 → CONTINUE；下一轮（轮次计数 +1、revision +1）完成目标。"""
    (tmp_path / "notes.txt").write_text("hi", encoding="utf-8")
    runtime, _ = await _runtime(
        tmp_path,
        [
            tool_stream([("c1", "read_file", {"path": "notes.txt"})]),
            text_stream("继续处理"),
            text_stream("先停一下"),
            tool_stream([("c2", "update_goal", {"action": "complete", "revision": 3})]),
            text_stream("完成了"),
        ],
    )
    try:
        sid, _ = await _seed_goal(
            runtime,
            max_rounds=3,
            conditions=[AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="notes.txt")],
        )
        host = RuntimeTaskHost(runtime)
        driver = PersistentTaskDriver(runtime, host, poll_interval_s=0.05)

        assert await driver.sweep_once() == [sid]
        first = (await driver.await_rounds())[sid]
        assert first.disposition is RoundDisposition.CONTINUE
        assert first.detail is not None and "1 次工具调用" in first.detail
        goal = fold_goal((await runtime.open_session(sid)).events)
        assert goal is not None
        assert goal.phase is GoalPhase.ACTIVE
        assert goal.rounds_started == 1
        assert goal.revision == 2

        assert await driver.sweep_once() == [sid]
        second = (await driver.await_rounds())[sid]
        assert second.disposition is RoundDisposition.COMPLETE
        goal = fold_goal((await runtime.open_session(sid)).events)
        assert goal is not None
        assert goal.phase is GoalPhase.COMPLETE
        assert goal.rounds_started == 2
    finally:
        await runtime.close()


async def test_round_budget_blocks_after_max_rounds(tmp_path: Path) -> None:
    """有进展但没收尾，轮次用尽 → blocked，原因写明预算上限，不再自动续跑。"""
    (tmp_path / "notes.txt").write_text("hi", encoding="utf-8")
    runtime, _ = await _runtime(
        tmp_path,
        [
            tool_stream([("c1", "read_file", {"path": "notes.txt"})]),
            text_stream("继续处理"),
            text_stream("先停一下"),
        ],
    )
    try:
        sid, _ = await _seed_goal(runtime, max_rounds=1)
        notices = _watch_notices(runtime)
        host = RuntimeTaskHost(runtime)
        driver = PersistentTaskDriver(runtime, host, poll_interval_s=0.05)

        assert await driver.sweep_once() == [sid]
        report = (await driver.await_rounds())[sid]
        assert report.disposition is RoundDisposition.BLOCK
        assert report.detail is not None and "最大轮次上限" in report.detail

        goal = fold_goal((await runtime.open_session(sid)).events)
        assert goal is not None
        assert goal.phase is GoalPhase.BLOCKED
        assert goal.blocker is not None and "最大轮次上限" in goal.blocker
        assert any("最大轮次上限" in notice.text for notice in notices)
        assert await driver.sweep_once() == []
    finally:
        await runtime.close()


async def test_denied_tool_blocks_with_authorization_reason(tmp_path: Path) -> None:
    """ASK 模式下后台轮次没有审批器：高风险工具 fail-closed，任务落成等待授权，不产生副作用。"""
    runtime, _ = await _runtime(
        tmp_path,
        [
            tool_stream([("c1", "write_file", {"path": "a.txt", "content": "x"})]),
            text_stream("没有权限"),
            text_stream("那算了"),
        ],
        permission=PermissionMode.ASK,
    )
    try:
        sid, _ = await _seed_goal(runtime)
        notices = _watch_notices(runtime)
        host = RuntimeTaskHost(runtime)
        driver = PersistentTaskDriver(runtime, host, poll_interval_s=0.05)

        assert await driver.sweep_once() == [sid]
        report = (await driver.await_rounds())[sid]
        assert report.disposition is RoundDisposition.BLOCK
        assert report.detail is not None and "需要授权或权限被拒绝" in report.detail
        assert not (tmp_path / "a.txt").exists(), "没有审批就不许写"
        assert any("等待授权" in notice.text for notice in notices)

        goal = fold_goal((await runtime.open_session(sid)).events)
        assert goal is not None
        assert goal.phase is GoalPhase.BLOCKED
    finally:
        await runtime.close()


async def test_approved_tool_runs_in_background_round(tmp_path: Path) -> None:
    """后台轮次不绕过审批：ASK 模式下经审批器批准后正常执行，且审批记录留在请求里。"""
    approver = ScriptedApprover(approved=True)
    runtime, _ = await _runtime(
        tmp_path,
        [
            tool_stream([("c1", "write_file", {"path": "a.txt", "content": "approved"})]),
            tool_stream([("c2", "update_goal", {"action": "complete", "revision": 2})]),
            text_stream("写完了"),
        ],
        permission=PermissionMode.ASK,
    )
    try:
        sid, _ = await _seed_goal(
            runtime,
            conditions=[
                AcceptanceCondition(kind=AcceptanceKind.FILE_EQUALS, path="a.txt", value="approved")
            ],
        )
        host = RuntimeTaskHost(runtime, approver=approver)
        driver = PersistentTaskDriver(runtime, host, poll_interval_s=0.05)

        assert await driver.sweep_once() == [sid]
        report = (await driver.await_rounds())[sid]
        assert report.disposition is RoundDisposition.COMPLETE

        assert len(approver.requests) == 1
        assert approver.requests[0].tool == "write_file"
        assert approver.requests[0].session_id == sid
        assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "approved"
        goal = fold_goal((await runtime.open_session(sid)).events)
        assert goal is not None
        assert goal.phase is GoalPhase.COMPLETE
    finally:
        await runtime.close()


async def test_session_host_refuses_when_busy(tmp_path: Path) -> None:
    """同一会话已被占用时，`with_session` 立刻返回 False（不等待、不抢写）。"""
    runtime, _ = await _runtime(tmp_path, [])
    try:
        sid, _ = await _seed_goal(runtime)
        host = RuntimeTaskHost(runtime)
        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[str] = []

        async def body(log: SessionLog, agent: object, bus: object) -> None:
            calls.append("first")
            started.set()
            await release.wait()

        first = asyncio.create_task(host.with_session(sid, body))
        await started.wait()
        assert await host.with_session(sid, body) is False
        release.set()
        assert await first is True
        assert calls == ["first"]
    finally:
        await runtime.close()


async def test_driver_does_not_launch_second_round_for_inflight_session(tmp_path: Path) -> None:
    """驱动器自己的在途表也守着：同一会话在跑时，再扫描不会启动第二个执行者。"""
    runtime, _ = await _runtime(
        tmp_path,
        [text_stream("想" * 400, chunk_size=1)],
        delay=0.05,
    )
    try:
        sid, _ = await _seed_goal(runtime)
        host = RuntimeTaskHost(runtime)
        driver = PersistentTaskDriver(runtime, host, poll_interval_s=0.05)

        assert await driver.sweep_once() == [sid]
        assert await driver.sweep_once() == [], "在途会话不许被重复启动"
        assert driver.inflight == (sid,)
        for _ in range(500):
            if sid in host.active_sessions:
                break
            await asyncio.sleep(0.005)
        assert sid in host.active_sessions
        await driver.stop()
        assert driver.reports[sid].disposition is RoundDisposition.NO_TRANSITION
    finally:
        await runtime.close()
