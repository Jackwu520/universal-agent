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
from unittest.mock import patch

import pytest

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from fakes.product_kit import ScriptedApprover
from universal_agent.agent.loop import Agent
from universal_agent.agent.runtime_events import (
    EVENT_NOTICE,
    NoticeRaised,
)
from universal_agent.bootstrap.application import Runtime
from universal_agent.bootstrap.persistent import (
    PersistentTaskDriver,
    RuntimeTaskHost,
)
from universal_agent.config.settings import Settings
from universal_agent.kernel.bus import TypedEventBus
from universal_agent.kernel.cancel import CancelCause
from universal_agent.kernel.goal import (
    AcceptanceCondition,
    AcceptanceKind,
    Goal,
    GoalAcceptance,
    GoalAction,
    GoalOrigin,
    GoalPhase,
    VerificationState,
)
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.security.permission import PermissionMode
from universal_agent.session.events import (
    SessionEventType,
    TurnEndReason,
)
from universal_agent.session.goal import SessionGoalService, fold_goal
from universal_agent.session.log import SessionLog
from universal_agent.task.driver import RoundDisposition
from universal_agent.task.rounds import RoundBody
from universal_agent.task.service import TaskManagementError, UnifiedTaskService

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


async def _wait_for_started_turn(host: RuntimeTaskHost, sid: str, fake: FakeLlm) -> None:
    # 宿主已登记不等于已派发：检查点落盘期间还没有 turn/end 可供断言。
    for _ in range(500):
        if sid in host.active_sessions and fake.requests:
            break
        await asyncio.sleep(0.005)
    assert sid in host.active_sessions
    assert fake.requests


async def test_user_cancel_pauses_goal_and_stops_round(tmp_path: Path) -> None:
    """用户取消正在跑的后台轮次 → 本轮 aborted/ user，目标落成 paused（不是静默丢失）。"""
    runtime, fake = await _runtime(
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
        await _wait_for_started_turn(host, sid, fake)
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
    runtime, fake = await _runtime(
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
        await _wait_for_started_turn(host, sid, fake)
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


@pytest.mark.parametrize("edit", ["none", "before_stop", "after_stop"])
async def test_stop_after_turn_end_does_not_rewrite_turn_or_allow_next_round(
    tmp_path: Path, edit: str
) -> None:
    (tmp_path / "input.txt").write_text("test", encoding="utf-8")
    runtime, _ = await _runtime(
        tmp_path,
        [
            tool_stream([("read", "read_file", {"path": "input.txt"})]),
            text_stream("正在整理"),
            text_stream("还需继续"),
        ],
    )
    driver = PersistentTaskDriver(runtime, RuntimeTaskHost(runtime))
    flush = SessionLog.flush
    ended, release = asyncio.Event(), asyncio.Event()
    held: list[SessionLog] = []

    async def hold_end(log: SessionLog, *, durable: bool = False) -> None:
        await flush(log, durable=durable)
        if log.events and log.events[-1].type is SessionEventType.TURN_END:
            held.append(log)
            ended.set()
            await release.wait()

    try:
        sid, _ = await _seed_goal(runtime)
        with patch.object(SessionLog, "flush", hold_end):
            assert await driver.sweep_once() == [sid]
            await asyncio.wait_for(ended.wait(), 5)
            original = (await runtime.open_session(sid)).events[-1]
            assert (
                original.type is SessionEventType.TURN_END and original.data["reason"] != "aborted"
            )
            assert (
                original.data["reason"] == "blocked"
                and original.data["error"]["code"] == "TURN_STOPPED"
            )
            result = next(e for e in held[0].events if e.type is SessionEventType.TOOL_RESULT)
            assert not result.message().is_error and result.data["execution"] == "executed"
            service = SessionGoalService(held[0], clock=runtime.clock)
            if edit == "before_stop":
                service.apply(GoalAction.EDIT, revision=2, max_rounds=5)
            with driver.request_user_stop(sid, "late") as hit:
                assert hit.signalled
            if edit == "after_stop":
                service.apply(GoalAction.EDIT, revision=2, max_rounds=5)
            release.set()
            report = (await asyncio.wait_for(driver.await_rounds(), 5))[sid]
        if edit == "after_stop":
            assert report.ran and report.detail == "driver target changed during stop"
            latest = fold_goal((await runtime.open_session(sid)).events)
            assert latest and latest.phase is GoalPhase.ACTIVE and latest.revision == 3
            return
        assert report.ran and report.disposition is RoundDisposition.PAUSE
        events = (await runtime.open_session(sid)).events
        assert [e for e in events if e.type is SessionEventType.TURN_END] == [original]
        assert sum(e.data.get("operation") == "pause" for e in events) == 1
        assert await driver.sweep_once() == []
    finally:
        release.set()
        await driver.stop()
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


class _BeforeLockHost(RuntimeTaskHost):
    """控制真实宿主拿锁前的窗口，不依赖机器速度或 sleep。"""

    def __init__(self, runtime: Runtime) -> None:
        super().__init__(runtime)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def with_session(self, session_id: str, body: RoundBody) -> bool:
        self.entered.set()
        await self.release.wait()
        return await super().with_session(session_id, body)


@pytest.mark.parametrize(
    "change", ["new_task", "pause_resume", "waiting", "lost", "root", "shutdown"]
)
async def test_scan_cannot_dispatch_a_replacement_or_revised_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    runtime, fake = await _runtime(tmp_path, [])
    host = _BeforeLockHost(runtime)
    driver = PersistentTaskDriver(runtime, host)
    try:
        sid, log = await _seed_goal(runtime)  # 残留可运行 Goal 也不能代跑。
        tasks = runtime.unified_tasks
        original = tasks.create("A", "A", "先登记", session_id=sid, workspace=str(tmp_path))
        tasks.set_run_state(original.id, "idle")
        with (
            patch.object(Agent, "send") as send,
            patch.object(Agent, "run_turn", return_value=None) as run,
        ):
            assert await driver.sweep_once() == [sid]
            await asyncio.wait_for(host.entered.wait(), 5)
            if change == "new_task":
                tasks.create("B", "B", "新任务", session_id=sid, workspace=str(tmp_path))
                replacement = tasks.set_run_state("B", "idle")
                assert replacement.revision == original.revision
                assert replacement.run_state == original.run_state
                assert tasks.dispatch_for_session(sid) is replacement
            elif change == "pause_resume":
                tasks.pause(original.id)
                tasks.resume(original.id)
            elif change == "waiting":
                tasks.set_run_state(original.id, "wait_approval")
            elif change == "lost":
                monkeypatch.setattr(tasks, "dispatch_for_session", lambda sid: None)
            elif change == "root":
                other = tmp_path / "other"
                other.mkdir()
                runtime.add_workspace(other)
                await runtime.store.update_meta(log.meta.model_copy(update={"cwd": str(other)}))
            else:
                driver.begin_shutdown()
            revision = original.revision
            host.release.set()
            report = (await asyncio.wait_for(driver.await_rounds(), 5))[sid]
            assert not report.ran and driver.completed_rounds == 0
            assert report.detail == (
                "driver stopping"
                if change == "shutdown"
                else "driver target changed before dispatch"
            )
            send.assert_not_called()
            run.assert_not_awaited()
            assert not fake.requests and original.revision == revision
            assert not any(tasks.has_any_dispatch(t.id) for t in tasks.list_tasks())
            restored = await runtime.open_session(sid)
            assert restored.events == log.events
            if change in ("new_task", "pause_resume"):
                assert await driver.sweep_once() == [sid]
                assert (await driver.await_rounds())[sid].ran
                assert driver.completed_rounds == 1
                expected = "B" if change == "new_task" else "A"
                send.assert_called_once()
                assert send.call_args.kwargs["task_id"] == expected
                run.assert_awaited_once()
                assert tasks.has_any_dispatch(expected)
            elif change == "waiting":
                assert await driver.sweep_once() == []
    finally:
        host.release.set()
        await driver.stop()
        await runtime.close()


@pytest.mark.parametrize(
    "change",
    [
        "edit",
        "replace",
        "formal",
        "malformed",
        "phase",
        "revision",
        "rounds_started",
        "max_rounds",
        "same_version",
    ],
)
async def test_scan_does_not_write_checkpoint_for_changed_goal(tmp_path: Path, change: str) -> None:
    runtime, fake = await _runtime(tmp_path, [])
    host = _BeforeLockHost(runtime)
    driver = PersistentTaskDriver(runtime, host)
    try:
        sid, log = await _seed_goal(runtime)
        assert await driver.sweep_once() == [sid]
        await asyncio.wait_for(host.entered.wait(), 5)
        if change == "formal":
            # ID/修订都可与旧 Goal 相同，来源仍必须匹配。
            runtime.unified_tasks.create("g1", "正式任务", "替代", session_id=sid)
        elif change == "malformed":
            log.append(SessionEventType.GOAL_CHANGE, {"operation": "edit", "goal": {"revision": 2}})
            await log.flush(durable=True)
        elif change in ("phase", "revision", "rounds_started", "max_rounds", "same_version"):
            raw = _goal(objective="变更但保留同一编号").model_dump(mode="json")
            if change != "same_version":
                del raw[change]
            log.append(SessionEventType.GOAL_CHANGE, {"operation": "edit", "goal": raw})
            await log.flush(durable=True)
        else:
            updated = _goal(objective="编辑后的任务").model_copy(
                update={"revision": 2} if change == "edit" else {"id": "g2"}
            )
            log.goal_change(
                updated, operation="edit" if change == "edit" else "create", turn=0, step=0
            )
            await log.flush(durable=True)
        with patch.object(Agent, "send") as send, patch.object(Agent, "run_turn") as run:
            host.release.set()
            report = (await asyncio.wait_for(driver.await_rounds(), 5))[sid]
            assert not report.ran and report.detail == "driver target changed before dispatch"
            assert not driver.completed_rounds and not fake.requests
            send.assert_not_called()
            run.assert_not_awaited()
        restored = await runtime.open_session(sid)
        assert restored.events == log.events
        goal = fold_goal(restored.events)
        assert goal is not None and goal.rounds_started == 0
        if change == "formal":
            assert not runtime.unified_tasks.has_any_dispatch("g1")
        if change in ("malformed", "phase", "revision", "rounds_started", "max_rounds"):
            assert await driver.sweep_once() == []
            assert (await runtime.open_session(sid)).events == log.events
            log.goal_change(
                _goal().model_copy(update={"revision": 3}), operation="edit", turn=0, step=0
            )
            await log.flush(durable=True)
            with patch.object(Agent, "run_turn", return_value=None) as run:
                assert await driver.sweep_once() == [sid]
                assert (await driver.await_rounds())[sid].ran
                run.assert_awaited_once()
    finally:
        host.release.set()
        await driver.stop()
        await runtime.close()


@pytest.mark.parametrize("before_host", [True, False])
async def test_user_stop_intercepts_only_this_queue_entry(
    tmp_path: Path, before_host: bool
) -> None:
    runtime, fake = await _runtime(tmp_path, [])
    host = _BeforeLockHost(runtime)
    driver = PersistentTaskDriver(runtime, host)
    try:
        sid, log = await _seed_goal(runtime)
        assert await driver.sweep_once() == [sid]
        if not before_host:
            await asyncio.wait_for(host.entered.wait(), 5)
        with driver.request_user_stop(sid, "first") as first:
            assert first.target and first.target.identifier == "g1" and not first.signalled
            with driver.request_user_stop(sid, "again") as second:
                assert second == first
                host.release.set()
                report = (await asyncio.wait_for(driver.await_rounds(), 5))[sid]
                assert not report.ran and not driver.inflight and driver.completed_rounds == 0
                assert report.detail == "user stop before dispatch"
                assert host.entered.is_set() is not before_host
                assert await driver.sweep_once() == []
            assert await driver.sweep_once() == []
        assert list((await runtime.open_session(sid)).events) == list(log.events)
        assert not fake.requests
        # 只阻发，不在调度器伪造持久化状态。业务层未暂停时应能重新申领。
        assert await driver.sweep_once() == [sid]
        with driver.request_user_stop(sid, "next") as next_hit:
            assert not next_hit.signalled
    finally:
        host.release.set()
        await driver.stop()
        await runtime.close()


async def test_completed_entry_and_old_waiter_cannot_retire_next_round(tmp_path: Path) -> None:
    runtime, _ = await _runtime(tmp_path, [])
    host = _BeforeLockHost(runtime)
    driver = PersistentTaskDriver(runtime, host)
    collected, release = asyncio.Event(), asyncio.Event()

    async def hold_result(*tasks, **options):
        results = await asyncio.gather(*tasks, **options)
        collected.set()
        await release.wait()
        return results

    try:
        sid, _ = await _seed_goal(runtime)
        assert await driver.sweep_once() == [sid]
        with driver.request_user_stop(sid, "first"):
            pass
        with patch("universal_agent.bootstrap.persistent.asyncio", wraps=asyncio) as module:
            module.gather = hold_result
            waiter = asyncio.create_task(driver.await_rounds())
            await asyncio.wait_for(collected.wait(), 5)
        assert driver.inflight == ()
        with driver.request_user_stop(sid, "done") as hit:
            assert hit.target is None and not hit.signalled
        assert await driver.sweep_once() == [sid]
        await asyncio.wait_for(host.entered.wait(), 5)
        release.set()
        old = (await asyncio.wait_for(waiter, 5))[sid]
        assert old.detail == "user stop before dispatch" and driver.inflight == (sid,)
        with driver.request_user_stop(sid, "new") as hit:
            assert hit.target is not None and not hit.signalled
        host.release.set()
        assert not (await driver.await_rounds())[sid].ran
    finally:
        release.set()
        host.release.set()
        await driver.stop()
        await runtime.close()


async def test_stop_while_scan_is_opening_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, fake = await _runtime(tmp_path, [])
    driver = PersistentTaskDriver(runtime, RuntimeTaskHost(runtime))
    opened, release = asyncio.Event(), asyncio.Event()
    original = runtime.open_session

    async def hold_open(session_id: str) -> SessionLog:
        log = await original(session_id)
        opened.set()
        await release.wait()
        return log

    try:
        sid, _ = await _seed_goal(runtime)
        monkeypatch.setattr(runtime, "open_session", hold_open)
        scan = asyncio.create_task(driver.sweep_once())
        await asyncio.wait_for(opened.wait(), 5)
        with driver.request_user_stop(sid, "stop") as hit:
            assert hit.target is None
            release.set()
            assert await asyncio.wait_for(scan, 5) == []
        assert not driver.inflight and not fake.requests
    finally:
        release.set()
        await driver.stop()
        await runtime.close()


@pytest.mark.parametrize(
    ("previous_abort", "stop_again"), [(True, True), (True, False), (False, True)]
)
async def test_resident_cancellation_at_goal_checkpoint_is_per_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous_abort: bool, stop_again: bool
) -> None:
    revision = 5 if stop_again else 2
    script = [
        tool_stream(
            [
                (
                    "block",
                    "update_goal",
                    {"action": "block", "reason": "需核对", "revision": revision},
                )
            ]
        ),
        text_stream("已标记阻塞"),
    ]
    if previous_abort:
        script.insert(0, text_stream("上一轮中止", chunk_size=1))
    runtime, fake = await _runtime(tmp_path, script)
    host = RuntimeTaskHost(runtime)
    driver = PersistentTaskDriver(runtime, host)
    flushed, release = asyncio.Event(), asyncio.Event()
    try:
        sid, log = await _seed_goal(runtime)
        bus = TypedEventBus()
        resident = runtime.agent(log, bus=bus)
        old = resident.cancel_token
        if previous_abort:

            async def abort_first(_chunk: object) -> None:
                old.cancel(CancelCause.DISPOSED, reason="previous")

            bus.on("agent/chunk", abort_first)
            resident.send("先前对话")
            result = await resident.run_turn()
            assert result and result.reason is TurnEndReason.ABORTED
            assert result.cancel_cause == "disposed" and fake.calls == 1

        async def resume(session_id: str) -> SessionLog:
            assert session_id == sid
            return log

        flush = SessionLog.flush

        async def checkpoint(current: SessionLog, *, durable: bool = False) -> None:
            await flush(current, durable=durable)
            if current is log and current.events[-1].data.get("operation") == "round_start":
                flushed.set()
                await release.wait()

        monkeypatch.setattr(runtime, "agent", lambda *_args, **_kw: resident)
        monkeypatch.setattr(runtime, "resume_session", resume)
        monkeypatch.setattr(SessionLog, "flush", checkpoint)
        assert await driver.sweep_once() == [sid]
        await asyncio.wait_for(flushed.wait(), 5)
        checkpoint_token = resident.cancel_token
        assert not checkpoint_token.cancelled and (checkpoint_token is old) is not previous_abort
        if stop_again:
            with driver.request_user_stop(sid, "now") as hit:
                assert hit.signalled
            assert host.cancel_active(sid, cause=CancelCause.DISPOSED)
            assert checkpoint_token.cause is CancelCause.USER and checkpoint_token.reason == "now"
        release.set()
        report = (await asyncio.wait_for(driver.await_rounds(), 5))[sid]
        if stop_again:
            assert not report.ran and report.disposition is RoundDisposition.PAUSE
            assert fake.calls == int(previous_abort) and resident.inbox.pending() == 0
            events = (await runtime.open_session(sid)).events
            assert sum(e.type is SessionEventType.TURN_START for e in events) == int(previous_abort)
            assert sum(e.data.get("operation") == "pause" for e in events) == 1
            goal = fold_goal(events)
            assert goal and goal.phase is GoalPhase.PAUSED and goal.rounds_started == 1
            assert await driver.sweep_once() == []
            SessionGoalService(log, clock=runtime.clock).apply(
                GoalAction.RESUME, author=GoalOrigin.USER, revision=goal.revision
            )
            await log.flush(durable=True)
            assert await driver.sweep_once() == [sid]
            report = (await asyncio.wait_for(driver.await_rounds(), 5))[sid]
            assert resident.cancel_token is not checkpoint_token
        assert report.ran and report.disposition is RoundDisposition.WAIT_BLOCKED
        assert driver.completed_rounds == 1 and not resident.cancel_token.cancelled
        assert fake.calls == int(previous_abort) + 2
        assert sum(e.data.get("operation") == "round_start" for e in log.events) == 1 + int(
            stop_again
        )
    finally:
        release.set()
        await driver.stop()
        await runtime.close()


@pytest.mark.parametrize("change", ["formal", "shutdown", "repair", "root", "user"])
async def test_goal_dispatch_rechecks_the_durable_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    runtime, fake = await _runtime(tmp_path, [text_stream("收到")] if change == "user" else [])
    host = RuntimeTaskHost(runtime)
    driver = PersistentTaskDriver(runtime, host)
    flushed = asyncio.Event()
    release = asyncio.Event()
    try:
        sid, log = await _seed_goal(runtime, max_rounds=1)
        if change == "user":
            resident = runtime.agent(log)
            resident.send("先前的对话")
            await resident.run_turn()
            assert len(fake.requests) == 1 and not resident.cancel_token.cancelled
            other_session = await runtime.new_session(title="不同会话的正式任务")
            tasks = runtime.unified_tasks
            tasks.create("g1", "同号任务", "不能更新通知", session_id=str(other_session.session_id))
            before = tasks.pause("g1").model_dump()

            async def resume(session_id: str) -> SessionLog:
                assert session_id == sid
                return log

            monkeypatch.setattr(runtime, "agent", lambda *_args, **_kw: resident)
            monkeypatch.setattr(runtime, "resume_session", resume)
        if change == "repair":
            # 剩最后一轮，半开修复的事件和本轮检查点都不应被误识别为改版。
            log.turn_start(1, task_id="g1", trigger="user")
            log.step_start(1, 1)
            await log.flush(durable=True)
        flush = SessionLog.flush

        async def checkpoint(current: SessionLog, *, durable: bool = False) -> None:
            await flush(current, durable=durable)
            if (
                durable
                and str(current.session_id) == sid
                and not flushed.is_set()
                and current.events[-1].data.get("operation") == "round_start"
            ):
                flushed.set()
                await release.wait()

        monkeypatch.setattr(SessionLog, "flush", checkpoint)
        with (
            patch.object(Agent, "send") as send,
            patch.object(Agent, "run_turn", return_value=None) as run,
        ):
            assert await driver.sweep_once() == [sid]
            await asyncio.wait_for(flushed.wait(), 5)
            if change == "formal":
                runtime.unified_tasks.create("g1", "正式任务", "替代", session_id=sid)
            elif change == "shutdown":
                driver.begin_shutdown()
            elif change == "root":
                other = tmp_path / "other"
                other.mkdir()
                runtime.add_workspace(other)
                runtime.switch_workspace(other)
                assert runtime.execution.workspace.root == other and log.meta.cwd == str(tmp_path)
            elif change == "user":
                assert host.cancel_active(sid, cause=CancelCause.USER, reason="用户取消")
            release.set()
            report = (await asyncio.wait_for(driver.await_rounds(), 5))[sid]
            events = (await runtime.open_session(sid)).events
            starts = [e for e in events if e.data.get("operation") == "round_start"]
            goal = fold_goal(events)
            assert len(starts) == 1 and goal is not None and goal.rounds_started == 1
            if change == "user":
                assert not report.ran and report.disposition is RoundDisposition.PAUSE
                assert not driver.completed_rounds and goal.phase is GoalPhase.PAUSED
                assert tasks.get("g1").model_dump() == before
                assert not any(
                    e.type is SessionEventType.TURN_START and e.seq > starts[0].seq for e in events
                )
                assert len(fake.requests) == 1
                send.assert_not_called()
                run.assert_not_awaited()
                assert await driver.sweep_once() == []
                return
            assert not fake.requests
            if change == "repair":
                assert report.ran and driver.completed_rounds == 1
                assert any(
                    e.type is SessionEventType.TURN_END and e.seq < starts[0].seq for e in events
                )
                send.assert_called_once()
                assert send.call_args.kwargs["task_id"] == "g1"
                run.assert_awaited_once()
            else:
                assert not report.ran and driver.completed_rounds == 0
                assert report.detail == (
                    "driver stopping after checkpoint"
                    if change == "shutdown"
                    else "driver target changed after checkpoint"
                )
                assert events[-1] == starts[0]
                send.assert_not_called()
                run.assert_not_awaited()
                if change == "formal":
                    assert not runtime.unified_tasks.has_any_dispatch("g1")
    finally:
        release.set()
        await driver.stop()
        await runtime.close()


async def test_failed_host_yields_its_single_slot_to_repaired_session(tmp_path: Path) -> None:
    runtime, fake = await _runtime(tmp_path, [text_stream("已处理"), text_stream("已完成")])
    driver = PersistentTaskDriver(runtime, RuntimeTaskHost(runtime))
    try:
        good, log = await _seed_goal(runtime)
        log.turn_start(1, task_id="g1", trigger="user")
        log.step_start(1, 1)
        await log.flush(durable=True)
        failed = await runtime.new_session(cwd=tmp_path / "missing")
        failed.goal_change(_goal(), operation="create", turn=0, step=0)
        await failed.flush(durable=True)
        bad = str(failed.session_id)
        with patch.object(runtime, "list_sessions", return_value=[failed.meta, log.meta]):
            assert await driver.sweep_once() == [bad]
            assert (await driver.await_rounds())[bad].detail == "driver error"
            assert not driver.completed_rounds and not fake.requests
            assert await driver.sweep_once() == [good]
            assert (await driver.await_rounds())[good].ran
            assert driver.completed_rounds == 1 and fake.calls == 2
        assert (await runtime.open_session(bad)).events == failed.events
        events = (await runtime.open_session(good)).events
        repaired = [
            e for e in events if e.type is SessionEventType.TURN_END and e.data.get("turn") == 1
        ]
        assert len(repaired) == 1 and repaired[0].data["reason"] == "interrupted"
        (checkpoint,) = [e.seq for e in events if e.data.get("operation") == "round_start"]
        (started,) = [
            e for e in events if e.type is SessionEventType.TURN_START and e.seq > checkpoint
        ]
        assert repaired[0].seq < checkpoint < started.seq
        assert started.data["turn"] == 2 and started.data["task_id"] == "g1"
        notes = [
            note for note in runtime.notifications.list_notifications() if note.session_id == good
        ]
        assert len(notes) == 1 and notes[0].task_id is None
        assert notes[0].type.value == "task_blocked"
        assert not runtime.notifications.list_for_task("g1")
    finally:
        await driver.stop()
        await runtime.close()


async def test_unreadable_binding_does_not_starve_the_next_session(tmp_path: Path) -> None:
    runtime, fake = await _runtime(tmp_path, [])
    driver = PersistentTaskDriver(runtime, RuntimeTaskHost(runtime))
    try:
        bad, bad_log = await _seed_goal(runtime)
        good_log = await runtime.new_session(title="可执行的会话")
        good = str(good_log.session_id)
        tasks = runtime.unified_tasks
        tasks.create("ok", "健康任务", "继续执行", session_id=good, workspace=str(tmp_path))
        dispatch = tasks.dispatch_for_session

        def damaged(session_id: str):
            if session_id == bad:
                raise TaskManagementError("TASK_STORE_CORRUPT", "cannot resolve")
            return dispatch(session_id)

        with (
            patch.object(runtime, "list_sessions", return_value=[bad_log.meta, good_log.meta]),
            patch.object(tasks, "dispatch_for_session", side_effect=damaged) as selected,
            patch.object(Agent, "send") as send,
            patch.object(Agent, "run_turn", return_value=None) as run,
        ):
            assert await driver.sweep_once() == [good]
            assert (await driver.await_rounds())[good].ran
            assert selected.call_args_list[0].args == (bad,)
            send.assert_called_once()
            assert send.call_args.kwargs["task_id"] == "ok"
            run.assert_awaited_once()
        assert driver.completed_rounds == 1 and not fake.requests
        assert (await runtime.open_session(bad)).events == bad_log.events
    finally:
        await driver.stop()
        await runtime.close()


async def test_cold_session_sweeps_do_not_scan_archive_per_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("universal_agent.task.service.MAX_RESIDENT_TASKS", 1)
    monkeypatch.setattr("universal_agent.task.service.MAX_ARCHIVED_TASKS", 0)
    runtime, _ = await _runtime(tmp_path, [])
    sessions = []
    try:
        tasks = runtime.unified_tasks
        for index in range(4):
            sid, _ = await _seed_goal(runtime)
            sessions.append(sid)
            task = tasks.create(f"cold-{index}", "旧记录", "不可重跑", session_id=sid)
            tasks.cancel(task.id)
        tasks.create("keep", "非会话任务", "占据常驻名额")
        archive = tasks.path.with_name(tasks.path.name + ".archive.jsonl")
    finally:
        await runtime.close()
    reopened, fake = await _runtime(tmp_path, [])
    driver = PersistentTaskDriver(reopened, RuntimeTaskHost(reopened))
    try:
        tasks = reopened.unified_tasks
        assert all(tasks.archive_blocks_dispatch(sid) for sid in sessions)
        with (
            patch.object(UnifiedTaskService, "_archive_rows", autospec=True) as reads,
            patch.object(reopened, "open_session", wraps=reopened.open_session) as loads,
        ):
            assert await driver.sweep_once() == []
            assert await driver.sweep_once() == []
            reads.assert_not_called()
            loads.assert_not_awaited()
        assert tasks.dispatch_for_session(sessions[0]).id == "cold-0"
        tasks.create("new", "新任务", "显式登记", session_id=sessions[0], workspace=str(tmp_path))
        assert not tasks.archive_blocks_dispatch(sessions[0])
        with (
            patch.object(Agent, "send") as send,
            patch.object(Agent, "run_turn", return_value=None),
        ):
            assert await driver.sweep_once() == [sessions[0]]
            assert (await driver.await_rounds())[sessions[0]].ran
            assert send.call_args.kwargs["task_id"] == "new"
        survivor = str((await reopened.new_session(title="常驻")).session_id)
        tasks.create(
            "healthy", "常驻任务", "保留首派", session_id=survivor, workspace=str(tmp_path)
        )
        assert not fake.requests
    finally:
        await driver.stop()
        await reopened.close()

    with archive.open("ab") as stream:
        stream.write(b"\xff\n")
    damaged, fake = await _runtime(tmp_path, [])
    driver = PersistentTaskDriver(damaged, RuntimeTaskHost(damaged))
    try:
        sid, log = await _seed_goal(damaged)
        damaged.unified_tasks.pause("new")
        with (
            patch.object(Agent, "send") as send,
            patch.object(Agent, "run_turn", return_value=None) as run,
        ):
            assert await driver.sweep_once() == [survivor]
            assert (await driver.await_rounds())[survivor].ran
            send.assert_called_once()
            assert send.call_args.kwargs["task_id"] == "healthy"
            run.assert_awaited_once()
        damaged.unified_tasks.pause("healthy")
        assert await driver.sweep_once() == []
        assert (await damaged.open_session(sid)).events == log.events
        assert not fake.requests
    finally:
        await driver.stop()
        await damaged.close()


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
    runtime, fake = await _runtime(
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
        await _wait_for_started_turn(host, sid, fake)
        await driver.stop()
        assert driver.reports[sid].disposition is RoundDisposition.NO_TRANSITION
    finally:
        await runtime.close()
