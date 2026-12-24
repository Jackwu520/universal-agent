"""用户/可信入口维护权威验收条件的 API 契约（FIX-R1 + 本地回环限制）。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from fakes.fake_llm import FakeLlm
from universal_agent.bootstrap.application import Runtime
from universal_agent.config.settings import Settings
from universal_agent.interfaces.api.app import create_app
from universal_agent.kernel.goal import (
    AcceptanceCondition,
    AcceptanceKind,
    Goal,
    GoalAcceptance,
    GoalPhase,
    VerificationSource,
    VerificationState,
)
from universal_agent.model.registry import (
    LlmRegistry,
    ModelSelection,
)
from universal_agent.security.permission import PermissionMode
from universal_agent.task.tools.goal import UpdateGoalArgs

SELECTION = ModelSelection(provider="fake", model="m")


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
    )


async def _runtime(tmp_path: Path) -> tuple[Runtime, str]:
    fake = FakeLlm([])
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    runtime = await Runtime.create(_settings(tmp_path), llm=registry)
    log = await runtime.new_session(title="goal-api")
    return runtime, str(log.session_id)


def test_user_goal_endpoints_manage_authoritative_acceptance(tmp_path: Path) -> None:
    runtime, sid = asyncio.run(_runtime(tmp_path))
    app = create_app(_settings(tmp_path), runtime=runtime)
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            created = client.post(
                f"/sessions/{sid}/goal",
                json={
                    "objective": "把结果写入 result.txt（内容 OK）",
                    "max_rounds": 3,
                    "conditions": [{"kind": "file_equals", "path": "result.txt", "value": "OK"}],
                    "source": "user:test",
                    "note": "用户明确给出的验收条件",
                },
            )
            assert created.status_code == 200, created.text
            goal = created.json()["goal"]
            assert goal["created_by"] == "user"
            assert goal["phase"] == "active"
            assert goal["revision"] == 1
            assert goal["acceptance"]["version"] == 1
            assert goal["acceptance"]["source"] == "user:test"
            assert goal["acceptance"]["note"] == "用户明确给出的验收条件"
            assert goal["acceptance"]["conditions"] == [
                {"kind": "file_equals", "path": "result.txt", "value": "OK"}
            ]

            # 已有未完成目标时不能再建第二个
            duplicate = client.post(
                f"/sessions/{sid}/goal",
                json={
                    "objective": "另一个目标",
                    "conditions": [{"kind": "file_exists", "path": "x.txt"}],
                },
            )
            assert duplicate.status_code == 409

            # 不带验收条件也可创建（只能等待人工确认）
            (tmp_path / "plain").mkdir(parents=True, exist_ok=True)
            other_runtime, other_sid = asyncio.run(_runtime(tmp_path / "plain"))
            other_app = create_app(_settings(tmp_path / "plain"), runtime=other_runtime)
            with TestClient(other_app, client=("127.0.0.1", 50000)) as other:
                plain = other.post(
                    f"/sessions/{other_sid}/goal",
                    json={"objective": "普通任务"},
                )
                assert plain.status_code == 200
                assert plain.json()["goal"]["acceptance"] is None

            # 旧 revision 被拒绝且不改状态
            stale = client.post(
                f"/sessions/{sid}/goal/acceptance",
                json={
                    "goal_id": goal["id"],
                    "revision": 99,
                    "conditions": [{"kind": "file_exists", "path": "result.txt"}],
                },
            )
            assert stale.status_code == 409
            assert stale.json()["detail"]["code"] == "GOAL_STALE"

            # 错误 goal_id 被拒绝
            wrong_id = client.post(
                f"/sessions/{sid}/goal/acceptance",
                json={
                    "goal_id": "g-other",
                    "revision": goal["revision"],
                    "conditions": [{"kind": "file_exists", "path": "result.txt"}],
                },
            )
            assert wrong_id.status_code == 409

            # 用户修改：objective + 条件替换 → revision+1、acceptance.version+1
            amended = client.post(
                f"/sessions/{sid}/goal/acceptance",
                json={
                    "goal_id": goal["id"],
                    "revision": goal["revision"],
                    "objective": "把结果写入 result.txt（内容 OK，并保留来源）",
                    "conditions": [
                        {"kind": "file_exists", "path": "result.txt"},
                        {"kind": "file_contains", "path": "result.txt", "value": "OK"},
                    ],
                    "source": "user:api",
                    "note": "补充条件",
                },
            )
            assert amended.status_code == 200, amended.text
            amended_goal = amended.json()["goal"]
            assert amended_goal["revision"] == 2
            assert "并保留来源" in amended_goal["objective"]
            assert amended_goal["acceptance"]["version"] == 2
            assert amended_goal["acceptance"]["source"] == "user:api"
            assert len(amended_goal["acceptance"]["conditions"]) == 2

            # 历史保留：两次快照都在事件日志里
            log = runtime_state_log(runtime, sid)
            operations = [
                e.data.get("operation")
                for e in log
                if getattr(e, "type", None) is not None and e.type.value == "goal/change"
            ]
            assert "amend" in operations
            versions = [
                ((e.data.get("goal") or {}).get("acceptance") or {}).get("version")
                for e in log
                if e.type.value == "goal/change" and isinstance(e.data.get("goal"), dict)
            ]
            assert 1 in versions and 2 in versions

            # 不存在的会话：404
            missing = client.post(
                "/sessions/nope/goal",
                json={"objective": "x"},
            )
            assert missing.status_code == 404

        # 非回环客户端被拒绝（本地回环限制，不等于身份鉴权）
        (tmp_path / "remote").mkdir(parents=True, exist_ok=True)
        remote_runtime, remote_sid = asyncio.run(_runtime(tmp_path / "remote"))
        remote_app = create_app(_settings(tmp_path / "remote"), runtime=remote_runtime)
        with TestClient(remote_app) as remote:
            blocked = remote.post(
                f"/sessions/{remote_sid}/goal",
                json={"objective": "外部请求"},
            )
            assert blocked.status_code == 403
            assert blocked.json()["detail"]["code"] == "LOCAL_LOOPBACK_ONLY"
            blocked_amend = remote.post(
                f"/sessions/{remote_sid}/goal/acceptance",
                json={
                    "goal_id": "g1",
                    "revision": 1,
                    "conditions": [{"kind": "file_exists", "path": "x.txt"}],
                },
            )
            assert blocked_amend.status_code == 403
            blocked_confirm = remote.post(
                f"/sessions/{remote_sid}/goal/confirm",
                json={"goal_id": "g1", "revision": 1},
            )
            assert blocked_confirm.status_code == 403
            assert blocked_confirm.json()["detail"]["code"] == "LOCAL_LOOPBACK_ONLY"
    finally:
        asyncio.run(runtime.close())


def runtime_state_log(runtime: Runtime, sid: str):
    """从磁盘重新读该会话事件流（验证持久化结果）。"""
    return asyncio.run(_events(runtime, sid))


async def _events(runtime: Runtime, sid: str):
    log = await runtime.open_session(sid)
    return log.events


def test_user_amend_invalidates_verification_and_keeps_history(tmp_path: Path) -> None:
    runtime, sid = asyncio.run(_runtime(tmp_path))

    async def seed_unverified() -> None:
        log = await runtime.open_session(sid)
        condition = AcceptanceCondition(
            kind=AcceptanceKind.FILE_EQUALS, path="result.txt", value="OK"
        )
        goal = Goal(
            id="g1",
            objective="把结果写入 result.txt（内容 OK）",
            phase=GoalPhase.ACTIVE,
            max_rounds=2,
            acceptance=GoalAcceptance(conditions=[condition], source="user:test", version=1),
        )
        log.goal_change(goal, operation="create", turn=0, step=0)
        completed = goal.model_copy(
            update={
                "phase": GoalPhase.COMPLETE,
                "revision": 2,
                "verification": None,
            }
        )
        log.goal_change(completed, operation="complete", turn=1, step=1)
        from universal_agent.session.goal import SessionGoalService

        service = SessionGoalService(log, clock=runtime.clock)
        service.record_verification(
            state=VerificationState.UNVERIFIED,
            reason="验收条件未满足：文件不存在：result.txt",
            evidence=("acceptance:file_equals:result.txt",),
            source=VerificationSource.PROGRAM,
        )
        await log.flush(durable=True)

    asyncio.run(seed_unverified())
    app = create_app(_settings(tmp_path), runtime=runtime)
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            before = client.get(f"/sessions/{sid}").json()
            assert before["goal"]["verification"]["state"] == "unverified"
            assert before["task"]["status"] == "unverified"
            revision = before["goal"]["revision"]

            amended = client.post(
                f"/sessions/{sid}/goal/acceptance",
                json={
                    "goal_id": before["goal"]["id"],
                    "revision": revision,
                    "conditions": [{"kind": "file_exists", "path": "result.txt"}],
                    "source": "user:api",
                    "note": "换一个更准确的验收条件",
                },
            )
            assert amended.status_code == 200, amended.text
            goal = amended.json()["goal"]
            assert goal["acceptance"]["version"] == 2
            # 旧核验结论作废（不能把旧结论挂在改过的条件上）
            assert goal["verification"] is None
            assert goal["revision"] == revision + 1

            # 历史核验事件仍在日志里，amend 事件追加在其后
            events = runtime_state_log(runtime, sid)
            ops = [e.data.get("operation") for e in events if e.type.value == "goal/change"]
            assert "verify" in ops
            assert ops[-1] == "amend"
            verify_events = [
                e
                for e in events
                if e.type.value == "goal/change" and e.data.get("operation") == "verify"
            ]
            assert len(verify_events) == 1
            assert ((verify_events[0].data.get("goal") or {}).get("verification") or {}).get(
                "state"
            ) == "unverified"
    finally:
        asyncio.run(runtime.close())


def test_model_tool_contract_only_allows_approved_command_acceptance() -> None:
    """P0-D 契约更新：无法伪造核验/来源字段；acceptance 仅接受非空 command_exit_zero。

    决策出处：P0-D 阶段简报（负责人 2026-12-24 拍板「定义时审批一次」「仅补空」）。
    原「acceptance 不在参数里」的绝对契约改为：acceptance 进入字段，但只允许
    create/edit 携带非空的 command_exit_zero；文件类条件、空列表、非 create/edit
    动作携带均被参数校验拒绝。verification / source / confirmed_goal_id /
    acceptance_approved 仍不在字段里，夹带被拒。
    """
    fields = set(UpdateGoalArgs.model_fields)
    assert "acceptance" in fields
    assert "acceptance_approved" not in fields
    assert "acceptance_source" not in fields
    assert "verification" not in fields
    assert "source" not in fields
    assert "confirmed_goal_id" not in fields
    with pytest.raises(ValidationError):
        UpdateGoalArgs.model_validate(
            {
                "action": "complete",
                "revision": 1,
                "verification": {"state": "verified", "source": "manual"},
            }
        )
    # 文件类条件只允许用户/API 设定：经模型工具提议一律拒绝。
    for file_condition in (
        {"kind": "file_exists", "path": "result.txt"},
        {"kind": "file_equals", "path": "result.txt", "value": "OK"},
        {"kind": "file_contains", "path": "result.txt", "value": "OK"},
    ):
        with pytest.raises(ValidationError):
            UpdateGoalArgs.model_validate(
                {"action": "create", "objective": "x", "acceptance": [file_condition]}
            )
    # 空列表视为无效/试图删除验收条件。
    with pytest.raises(ValidationError):
        UpdateGoalArgs.model_validate({"action": "edit", "revision": 1, "acceptance": []})
    # 非 create/edit 动作不能携带 acceptance（即使内容是合法命令）。
    for action in ("pause", "resume", "complete", "block", "clear"):
        with pytest.raises(ValidationError):
            UpdateGoalArgs.model_validate(
                {
                    "action": action,
                    "revision": 1,
                    "acceptance": [
                        {"kind": "command_exit_zero", "path": ".", "command": "echo ok"}
                    ],
                }
            )
    # 合法 command_exit_zero（action=create）通过参数校验。
    valid = UpdateGoalArgs.model_validate(
        {
            "action": "create",
            "objective": "生成 result.txt 并让检查通过",
            "acceptance": [
                {"kind": "command_exit_zero", "path": ".", "command": "echo ok", "timeout_s": 30}
            ],
        }
    )
    assert valid.acceptance is not None
    # 工具参数用紧凑的 CommandAcceptanceProposal（kind 为 Literal），落盘时才转成
    # kernel 的 AcceptanceCondition（kind 为 AcceptanceKind 枚举）；两者值相等。
    assert valid.acceptance[0].kind == AcceptanceKind.COMMAND_EXIT_ZERO
    assert valid.acceptance[0].timeout_s == 30
