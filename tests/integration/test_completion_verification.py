"""完成验证闭环（TASK-FIX-01）：模型声明 ≠ 已验证；结论持久化且重启一致。

覆盖终审补充验收里的关键情形：

- 只声明 complete、没有实际执行证据 → 不得判 COMPLETE（持久化为 unverified）；
- 声明所在轮次有失败/未收尾的工具执行 → 不得判 COMPLETE；
- 有成功写入且实际产物与写入记录一致 → 判 COMPLETE 并持久化 verified；
- 重启后从磁盘重放，结论保持一致（不会因为没有内存状态就悄悄变成"已完成"）；
- 人工确认走显式 API 路径（写进目标快照，可审计），且只对已声明完成的目标生效。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.context.session.events import SessionEventType
from universal_agent.agent.context.session.goal import fold_goal
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.types.goal import Goal, GoalPhase, VerificationState
from universal_agent.agent.runtime.state.events import EVENT_NOTICE, NoticeRaised
from universal_agent.agent.runtime.task import driver as task_driver
from universal_agent.agent.runtime.task.driver import TaskStatus
from universal_agent.interfaces.api.app import create_app
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.bootstrap.persistent import (
    PersistentTaskDriver,
    RoundDisposition,
    RuntimeTaskHost,
)
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

SELECTION = ModelSelection(provider="fake", model="m")


def _settings(
    tmp_path: Path,
    *,
    permission: PermissionMode = PermissionMode.ALLOW,
    max_steps: int = 24,
) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=permission,
        max_steps=max_steps,
        task_driver=False,
    )


async def _runtime(
    tmp_path: Path,
    script: list[object],
    *,
    permission: PermissionMode = PermissionMode.ALLOW,
    max_steps: int = 24,
) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    settings = _settings(tmp_path, permission=permission, max_steps=max_steps)
    runtime = await Runtime.create(settings, llm=registry)
    return runtime, fake


async def _seed_goal(
    runtime: Runtime, *, objective: str = "把结果写入 result.txt（内容 OK）"
) -> str:
    log = await runtime.new_session(title="verify")
    log.goal_change(
        Goal(id="g1", objective=objective, phase=GoalPhase.ACTIVE, max_rounds=3),
        operation="create",
        turn=0,
        step=0,
    )
    await log.flush(durable=True)
    return str(log.session_id)


def _watch_notices(runtime: Runtime) -> list[NoticeRaised]:
    seen: list[NoticeRaised] = []

    async def handler(payload: NoticeRaised) -> None:
        seen.append(payload)

    runtime.notice_bus.on(EVENT_NOTICE, handler)
    return seen


async def _drive_one_round(runtime: Runtime, sid: str):
    host = RuntimeTaskHost(runtime)
    driver = PersistentTaskDriver(runtime, host, poll_interval_s=0.05)
    assert await driver.sweep_once() == [sid]
    report = (await driver.await_rounds())[sid]
    return report


async def test_declared_complete_without_artifact_is_unverified(tmp_path: Path) -> None:
    """CV2：模型只调 update_goal complete、没写任何产物 → unverified（不是 complete）。"""
    runtime, _ = await _runtime(
        tmp_path,
        [
            tool_stream([("c1", "update_goal", {"action": "complete", "revision": 2})]),
            text_stream("完成了"),
        ],
    )
    try:
        sid = await _seed_goal(runtime)
        notices = _watch_notices(runtime)
        report = await _drive_one_round(runtime, sid)
        assert report.disposition is RoundDisposition.COMPLETE_UNVERIFIED

        log = await runtime.open_session(sid)
        goal = fold_goal(log.events)
        assert goal is not None
        assert goal.phase is GoalPhase.COMPLETE
        assert goal.verification is not None
        assert goal.verification.state is VerificationState.UNVERIFIED
        assert "缺少实际执行证据" in goal.verification.reason

        assessment = task_driver.assess_task(log.events)
        assert assessment.status is TaskStatus.UNVERIFIED
        assert not assessment.drivable
        assert not (tmp_path / "result.txt").exists()
        # 通知不能把未验证的声明说成"已完成"
        assert notices and "未通过核验" in notices[0].text
    finally:
        await runtime.close()


async def test_failed_tool_in_completion_turn_is_unverified(tmp_path: Path) -> None:
    """CV4：声明所在轮次有失败的工具执行 → 该轮的证据不可信，判 unverified。"""
    runtime, _ = await _runtime(
        tmp_path,
        [
            tool_stream([("c1", "read_file", {"path": "missing_input.txt"})]),
            tool_stream([("c2", "update_goal", {"action": "complete", "revision": 2})]),
            text_stream("完成了"),
        ],
    )
    try:
        sid = await _seed_goal(runtime)
        report = await _drive_one_round(runtime, sid)
        assert report.disposition is RoundDisposition.COMPLETE_UNVERIFIED

        log = await runtime.open_session(sid)
        goal = fold_goal(log.events)
        assert goal is not None
        assert goal.verification is not None
        assert goal.verification.state is VerificationState.UNVERIFIED
        assert "失败" in goal.verification.reason
        assert task_driver.assess_task(log.events).status is TaskStatus.UNVERIFIED
    finally:
        await runtime.close()


async def test_write_artifact_matches_and_survives_restart(tmp_path: Path) -> None:
    """CV5 + 重启一致性：有成功写入且实际文件与写入一致 → verified，重启后仍 complete。"""
    runtime, _ = await _runtime(
        tmp_path,
        [
            tool_stream([("c1", "write_file", {"path": "result.txt", "content": "OK"})]),
            tool_stream([("c2", "update_goal", {"action": "complete", "revision": 2})]),
            text_stream("写完了"),
        ],
    )
    sid = ""
    try:
        sid = await _seed_goal(runtime)
        notices = _watch_notices(runtime)
        report = await _drive_one_round(runtime, sid)
        assert report.disposition is RoundDisposition.COMPLETE
        assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "OK"

        log = await runtime.open_session(sid)
        goal = fold_goal(log.events)
        assert goal is not None
        assert goal.phase is GoalPhase.COMPLETE
        assert goal.verification is not None
        assert goal.verification.state is VerificationState.VERIFIED
        assert "write_file" in goal.verification.evidence
        assert any("已完成并通过核验" in notice.text for notice in notices)
    finally:
        await runtime.close()

    # 新进程：只有磁盘日志，没有任何内存状态。
    runtime2, _ = await _runtime(tmp_path, [])
    try:
        log2 = await runtime2.open_session(sid)
        goal2 = fold_goal(log2.events)
        assert goal2 is not None
        assert goal2.phase is GoalPhase.COMPLETE
        assert goal2.verification is not None
        assert goal2.verification.state is VerificationState.VERIFIED
        assessment = task_driver.assess_task(log2.events)
        assert assessment.status is TaskStatus.COMPLETE
        assert assessment.completion is not None and assessment.completion.verified
    finally:
        await runtime2.close()


async def test_unverified_persists_across_restart(tmp_path: Path) -> None:
    """核验失败结论落盘：重启后仍是 unverified，不能悄悄变回可驱动/已完成。"""
    runtime, _ = await _runtime(
        tmp_path,
        [
            tool_stream([("c1", "update_goal", {"action": "complete", "revision": 2})]),
            text_stream("完成了"),
        ],
    )
    sid = ""
    try:
        sid = await _seed_goal(runtime)
        await _drive_one_round(runtime, sid)
        events = (await runtime.open_session(sid)).events
        assert any(
            e.type is SessionEventType.GOAL_CHANGE and e.data.get("operation") == "verify"
            for e in events
        )
    finally:
        await runtime.close()

    runtime2, _ = await _runtime(tmp_path, [])
    try:
        log2 = await runtime2.open_session(sid)
        goal2 = fold_goal(log2.events)
        assert goal2 is not None
        assert goal2.verification is not None
        assert goal2.verification.state is VerificationState.UNVERIFIED
        assessment = task_driver.assess_task(log2.events)
        assert assessment.status is TaskStatus.UNVERIFIED
        assert not assessment.drivable
        host = RuntimeTaskHost(runtime2)
        driver = PersistentTaskDriver(runtime2, host, poll_interval_s=0.05)
        assert await driver.sweep_once() == [], "未验证的目标不该被自动续跑或再次驱动"
    finally:
        await runtime2.close()


async def test_max_steps_blocked_after_complete_is_persisted_unverified(tmp_path: Path) -> None:
    """CV6：max_steps=1 时 complete 之后该轮以 blocked 收尾 → 明确未验证且持久化。"""
    runtime, _ = await _runtime(
        tmp_path,
        [tool_stream([("c1", "update_goal", {"action": "complete", "revision": 2})])],
        max_steps=1,
    )
    try:
        sid = await _seed_goal(runtime)
        report = await _drive_one_round(runtime, sid)
        assert report.disposition is RoundDisposition.COMPLETE_UNVERIFIED

        log = await runtime.open_session(sid)
        goal = fold_goal(log.events)
        assert goal is not None
        assert goal.phase is GoalPhase.COMPLETE
        assert goal.verification is not None
        assert goal.verification.state is VerificationState.UNVERIFIED
        assert "不是 completed" in goal.verification.reason
        assert task_driver.assess_task(log.events).status is TaskStatus.UNVERIFIED
        assert not (tmp_path / "result.txt").exists()
    finally:
        await runtime.close()


def test_manual_confirm_endpoint_promotes_unverified_goal(tmp_path: Path) -> None:
    """人工确认走显式 API：未验证 → verified，并留下原因与证据，GET 投影同步更新。"""

    async def setup() -> tuple[Runtime, str]:
        runtime, _ = await _runtime(
            tmp_path,
            [
                tool_stream([("c1", "update_goal", {"action": "complete", "revision": 2})]),
                text_stream("完成了"),
            ],
        )
        sid = await _seed_goal(runtime)
        await _drive_one_round(runtime, sid)
        return runtime, sid

    runtime, sid = asyncio.run(setup())
    app = create_app(_settings(tmp_path), runtime=runtime)
    with TestClient(app) as client:
        before = client.get(f"/sessions/{sid}").json()
        assert before["task"]["status"] == "unverified"
        assert before["task"]["completion_verified"] is False
        assert before["goal"]["verification"]["state"] == "unverified"

        response = client.post(
            f"/sessions/{sid}/goal/confirm",
            json={"note": "我核对过产物，可以确认完成"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["confirmed"] is True
        assert body["goal"]["verification"]["state"] == "verified"
        assert body["goal"]["verification"]["evidence"] == ["manual_confirmation"]
        assert "用户人工确认完成" in body["goal"]["verification"]["reason"]
        assert "我核对过产物" in body["goal"]["verification"]["reason"]

        after = client.get(f"/sessions/{sid}").json()
        assert after["task"]["status"] == "complete"
        assert after["task"]["completion_verified"] is True
        assert after["goal"]["verification"]["state"] == "verified"

    # 会话里没有"已声明完成"的目标：端点拒绝而不是偷偷新建/改目标。
    (tmp_path / "active").mkdir(parents=True, exist_ok=True)

    async def setup_active() -> tuple[Runtime, str]:
        runtime2, _ = await _runtime(tmp_path / "active", [])
        sid2 = await _seed_goal(runtime2)
        return runtime2, sid2

    runtime2, sid2 = asyncio.run(setup_active())
    app2 = create_app(_settings(tmp_path / "active"), runtime=runtime2)
    with TestClient(app2) as client:
        assert client.post(f"/sessions/{sid2}/goal/confirm").status_code == 400
