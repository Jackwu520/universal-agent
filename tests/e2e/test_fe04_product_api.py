"""FE-04 产品接口层（HTTP API）集成测试。

覆盖：任务聚合/分页/筛选与聚合详情、任务控制（暂停/恢复/清除/重新核验/取消）、
恢复诊断、审批元信息与推送、通知历史与确认、会话事件回放白名单与 SSE 补帧、
记忆与经历的增删改查/状态流转/作用域与回环限制、提醒/作业/运行信息、
附件上传下载，以及 UA-2 增量接口在旧后端上的明确降级（503 FEATURE_UNAVAILABLE）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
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
from universal_agent.session.events import TurnEndReason
from universal_agent.session.goal import SessionGoalService

SELECTION = ModelSelection(provider="fake", model="m")
LOOPBACK = ("127.0.0.1", 51234)


def _test_client(app, **kwargs):
    """FIX-02：管理接口需要本机管理凭据；测试从 app state 读取并注入 header。"""
    hdr = dict(kwargs.pop("headers", {}))
    hdr.setdefault("x-ua-control-token", app.state.admin_token)
    return TestClient(app, client=LOOPBACK, headers=hdr, **kwargs)


# 1x1 像素 PNG（合法图片，用于附件上传测试）
TINY_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="


def _settings(
    tmp_path: Path,
    *,
    permission: PermissionMode = PermissionMode.ALLOW,
    driver: bool = False,
    poll: float = 0.02,
) -> Settings:
    data = tmp_path / ".ua"
    return Settings(
        workspace=tmp_path,
        env_file=tmp_path / ".env",
        data_dir=data,
        skills_dir=data / "skills",
        memory_file=data / "memory.jsonl",
        permission=permission,
        task_driver=driver,
        task_driver_poll_s=poll,
        task_driver_max_concurrent=1,
    )


def _runtime(settings: Settings, script: list[object]) -> tuple[Runtime, FakeLlm]:
    fake = FakeLlm(script)
    registry = LlmRegistry()
    registry.register(fake, name="fake", make_default=SELECTION)
    return asyncio.run(Runtime.create(settings, llm=registry)), fake


def _wait_for[T](predicate: Callable[[], T | None], *, what: str, timeout: float = 8.0) -> T:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _seed_goal(
    rt: Runtime,
    sid: str,
    *,
    goal_id: str = "g1",
    objective: str = "把报告写完",
    phase: GoalPhase = GoalPhase.ACTIVE,
    max_rounds: int = 3,
) -> None:
    async def go() -> None:
        log = await rt.open_session(sid)
        log.goal_change(
            Goal(id=goal_id, objective=objective, phase=phase, max_rounds=max_rounds),
            operation="create",
            turn=0,
            step=0,
        )
        await log.flush(durable=True)

    asyncio.run(go())


def _seed_complete_unverified(
    rt: Runtime,
    sid: str,
    *,
    goal_id: str = "g1",
    path: str = "result.txt",
    value: str = "OK",
) -> None:
    """构造「已声明完成、但权威验收条件未通过核验」的目标现场（与既有验收测试同构）。"""

    async def go() -> None:
        log = await rt.open_session(sid)
        condition = AcceptanceCondition(kind=AcceptanceKind.FILE_EQUALS, path=path, value=value)
        goal = Goal(
            id=goal_id,
            objective=f"把 {value} 写入 {path}",
            phase=GoalPhase.ACTIVE,
            max_rounds=2,
            acceptance=GoalAcceptance(conditions=[condition], source="user:test", version=1),
        )
        log.goal_change(goal, operation="create", turn=0, step=0)
        log.turn_start(1)
        completed = goal.model_copy(
            update={"phase": GoalPhase.COMPLETE, "revision": 2, "verification": None}
        )
        log.goal_change(completed, operation="complete", turn=1, step=1)
        log.turn_end(1, TurnEndReason.COMPLETED)
        SessionGoalService(log, clock=rt.clock).record_verification(
            state=VerificationState.UNVERIFIED,
            reason=f"验收条件未满足：文件内容不匹配 {path}",
            evidence=(f"acceptance:file_equals:{path}",),
            source=VerificationSource.PROGRAM,
        )
        await log.flush(durable=True)

    asyncio.run(go())


# ———————————————————————————— 运行时信息与旧后端降级 ————————————————————————————


def test_runtime_info_settings_budget_and_ua2_degrade(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime, _ = _runtime(settings, [])
    app = create_app(settings, runtime=runtime)
    try:
        with _test_client(app) as client:
            info = client.get("/runtime/info")
            assert info.status_code == 200
            body = info.json()
            # 合并后：前端产品接口层跑在新后端（UA-2 统一架构）上，能力探测如实反映。
            assert body["backend"] == "ua-2"
            features = body["features"]
            assert features["tasks"] is True
            assert features["approvals"] is True
            assert features["notices_push"] is True
            assert features["notices_history"] is True
            assert features["managed_jobs"] is False
            # 新语义：图片附件走 SendMessage → ImageBlock 的多模态链路，由附件装配决定；
            # 不再硬编码 False（旧 flag 与实际上传能力相反）。
            assert features["multimodal_send"] is True
            # 新后端具备 heartbeat/scheduler/event_rules/proactive 全部 UA-2 能力。
            assert features["heartbeat"] is True
            assert features["scheduler"] is True
            assert features["event_rules"] is True
            assert features["proactive"] is True
            assert body["workspace"] == str(tmp_path)
            assert body["notice_bus"] is True

            # settings 附带模型预算视图
            st = client.get("/settings").json()
            budget = st.get("llm_budget")
            assert isinstance(budget, dict)
            assert "context_window" in budget and "max_output_tokens" in budget

            # 合并后 UA-2 能力已接入：这些路由返回 200，不再 503 降级。
            for path in ("/heartbeat/status", "/schedules", "/events/rules", "/proactive/status"):
                resp = client.get(path)
                assert resp.status_code == 200, (path, resp.text)
    finally:
        asyncio.run(runtime.close())


def test_session_task_memory_and_context_on_old_backend(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime, _ = _runtime(settings, [])
    app = create_app(settings, runtime=runtime)
    try:
        with _test_client(app) as client:
            sid = client.post("/sessions", json={"title": "ctx"}).json()["session_id"]
            ctx = client.get(f"/sessions/{sid}/context")
            assert ctx.status_code == 200
            body = ctx.json()
            assert body["session_id"] == sid
            assert body["context_2_0"] is False
            assert isinstance(body["budgets"], dict)
            assert "compactions" in body and "diagnostics" in body and "trims" in body

            tm = client.get(f"/sessions/{sid}/task-memory")
            assert tm.status_code == 200
            tm_body = tm.json()
            assert tm_body["session_id"] == sid
            assert tm_body["context_2_0"] is False
            assert tm_body["records"] == [] and tm_body["lifecycle"] == []

            assert client.get("/sessions/nope/context").status_code == 404
    finally:
        asyncio.run(runtime.close())


# ———————————————————————————— 任务聚合查询 ————————————————————————————


def test_tasks_aggregate_filter_paginate_and_errors(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime, _ = _runtime(settings, [])
    app = create_app(settings, runtime=runtime)
    try:
        with _test_client(app) as client:
            s1 = client.post("/sessions", json={"title": "one"}).json()["session_id"]
            s2 = client.post("/sessions", json={"title": "two"}).json()["session_id"]
            s3 = client.post("/sessions", json={"title": "three"}).json()["session_id"]
            # 任务中心只聚合有任务/目标的会话（普通聊天不入视图）：三个会话都种
            # goal，其中一个暂停态用于覆盖 status 筛选。
            _seed_goal(runtime, s1, goal_id="g1", objective="备份资料")
            _seed_goal(runtime, s2, goal_id="g2", objective="写报告")
            _seed_goal(runtime, s3, goal_id="g3", objective="整理清单", phase=GoalPhase.PAUSED)

            first = client.get("/task-views", params={"limit": 2})
            assert first.status_code == 200
            body = first.json()
            assert body["total"] == 3
            assert body["scanned"] == 3
            assert body["truncated"] is False
            assert body["errors"] == 0
            assert len(body["items"]) == 2
            assert body["next_cursor"] == "2"
            item = body["items"][0]
            for key in (
                "session_id",
                "task_status",
                "goal_id",
                "revision",
                "updated_at",
                "pending_approvals",
                "actions",
            ):
                assert key in item, key
            assert set(item["actions"]) >= {
                "pause",
                "resume",
                "clear",
                "cancel_turn",
                "cancel_driver",
                "confirm",
                "reverify",
            }

            second = client.get("/task-views", params={"limit": 2, "cursor": body["next_cursor"]})
            assert second.status_code == 200
            second_body = second.json()
            assert second_body["next_cursor"] is None
            seen = {entry["session_id"] for entry in body["items"] + second_body["items"]}
            assert seen == {s1, s2, s3}

            # goal_id 筛选
            by_goal = client.get("/task-views", params={"goal_id": "g2"}).json()
            assert by_goal["total"] == 1
            assert by_goal["items"][0]["session_id"] == s2
            assert by_goal["items"][0]["task_status"] == "active"

            # status 筛选：三个会话都有 goal，no_goal（走 task_status 分支）为空。
            # 注意 "paused"/"active"/"blocked" 属于 UnifiedTaskStatus 值集，会走
            # item["status"] 分支（legacy 投影恒为 unknown），筛不出 legacy 会话。
            no_goal = client.get("/task-views", params={"status": "no_goal"}).json()
            assert {e["session_id"] for e in no_goal["items"]} == set()

            # 非法参数
            bad_status = client.get("/task-views", params={"status": "bogus"})
            assert bad_status.status_code == 400
            assert bad_status.json()["detail"]["code"] == "INVALID_STATUS"
            bad_cursor = client.get("/task-views", params={"cursor": "abc"})
            assert bad_cursor.status_code == 400
            assert bad_cursor.json()["detail"]["code"] == "INVALID_CURSOR"
            assert client.get("/task-views", params={"cursor": "-1"}).status_code == 400
            assert client.get("/task-views", params={"limit": 0}).status_code == 422

            # 单个任务详情带恢复诊断
            detail = client.get(f"/task-views/{s2}")
            assert detail.status_code == 200
            d = detail.json()
            assert d["session_id"] == s2
            assert isinstance(d["recovery"], dict)
            assert "can_resume" in d["recovery"]
            assert client.get("/tasks/nope").status_code == 404

            # 恢复诊断独立端点
            rec = client.get(f"/sessions/{s2}/recovery")
            assert rec.status_code == 200
            assert rec.json()["session_id"] == s2
            assert "recovery" in rec.json() and "task" in rec.json()
            assert client.get("/sessions/nope/recovery").status_code == 404

            # 子代理列表（无子会话时为空，但形状稳定）
            subs = client.get(f"/sessions/{s2}/subagents")
            assert subs.status_code == 200
            assert subs.json() == {"parent_session_id": s2, "count": 0, "items": []}
            assert client.get("/sessions/nope/subagents").status_code == 404
    finally:
        asyncio.run(runtime.close())


# ———————————————————————————— 任务控制（CAS） ————————————————————————————


def test_goal_pause_resume_clear_and_cas_conflicts(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime, _ = _runtime(settings, [])
    app = create_app(settings, runtime=runtime)
    try:
        with _test_client(app) as client:
            sid = client.post("/sessions", json={"title": "ctl"}).json()["session_id"]
            _seed_goal(runtime, sid, objective="写报告")
            goal = client.get(f"/sessions/{sid}").json()["goal"]
            rev = goal["revision"]
            assert goal["phase"] == "active"

            # revision 过期 → 409
            stale = client.post(
                f"/sessions/{sid}/goal/pause", json={"goal_id": "g1", "revision": rev + 1}
            )
            assert stale.status_code == 409
            assert stale.json()["detail"]["code"] == "GOAL_REVISION_MISMATCH"
            # goal_id 不匹配 → 409
            wrong_id = client.post(
                f"/sessions/{sid}/goal/pause", json={"goal_id": "gX", "revision": rev}
            )
            assert wrong_id.status_code == 409
            assert wrong_id.json()["detail"]["code"] == "GOAL_ID_MISMATCH"

            # 暂停
            paused = client.post(
                f"/sessions/{sid}/goal/pause",
                json={"goal_id": "g1", "revision": rev, "note": "先停一下"},
            )
            assert paused.status_code == 200, paused.text
            pbody = paused.json()
            assert pbody["goal"]["phase"] == "paused"
            assert pbody["task"]["status"] == "paused"
            assert pbody["task"]["actions"]["resume"] is True
            rev2 = pbody["goal"]["revision"]
            assert rev2 > rev

            # 恢复
            resumed = client.post(
                f"/sessions/{sid}/goal/resume", json={"goal_id": "g1", "revision": rev2}
            )
            assert resumed.status_code == 200, resumed.text
            assert resumed.json()["goal"]["phase"] == "active"
            rev3 = resumed.json()["goal"]["revision"]

            # 清除
            cleared = client.post(
                f"/sessions/{sid}/goal/clear", json={"goal_id": "g1", "revision": rev3}
            )
            assert cleared.status_code == 200, cleared.text
            cbody = cleared.json()
            assert cbody["cleared"] is True
            assert cbody["goal"] is None
            assert cbody["previous_goal_id"] == "g1"
            assert client.get(f"/sessions/{sid}").json()["goal"] is None

            # 没有目标时控制 → 409 GOAL_STATE_CONFLICT
            s2 = client.post("/sessions", json={"title": "empty"}).json()["session_id"]
            none_goal = client.post(
                f"/sessions/{s2}/goal/pause", json={"goal_id": "g1", "revision": 1}
            )
            assert none_goal.status_code == 409
            assert none_goal.json()["detail"]["code"] == "GOAL_STATE_CONFLICT"

            # 请求校验：revision >= 1
            assert (
                client.post(f"/sessions/{sid}/goal/pause", json={"goal_id": "g1", "revision": 0})
            ).status_code == 422
    finally:
        asyncio.run(runtime.close())


def test_goal_reverify_rejects_wrong_content_then_passes(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime, _ = _runtime(settings, [])
    app = create_app(settings, runtime=runtime)
    try:
        (tmp_path / "result.txt").write_text("WRONG", encoding="utf-8")
        with _test_client(app) as client:
            # 未完成（active）的目标不能重新核验
            s_active = client.post("/sessions", json={"title": "active"}).json()["session_id"]
            _seed_goal(runtime, s_active, objective="还没做完")
            active_goal = client.get(f"/sessions/{s_active}").json()["goal"]
            conflict = client.post(
                f"/sessions/{s_active}/goal/reverify",
                json={"goal_id": "g1", "revision": active_goal["revision"]},
            )
            assert conflict.status_code == 409
            assert conflict.json()["detail"]["code"] == "GOAL_STATE_CONFLICT"

            # 已完成但核验未通过的目标：内容错误时重新核验仍不通过
            sid = client.post("/sessions", json={"title": "reverify"}).json()["session_id"]
            _seed_complete_unverified(runtime, sid)
            before = client.get(f"/sessions/{sid}").json()
            assert before["task"]["status"] == "unverified"
            assert before["task"]["completion_verified"] is False
            goal = before["goal"]
            failed = client.post(
                f"/sessions/{sid}/goal/reverify",
                json={"goal_id": goal["id"], "revision": goal["revision"]},
            )
            assert failed.status_code == 200, failed.text
            fbody = failed.json()
            assert fbody["verified"] is False
            assert fbody["task"]["completion_verified"] is False
            assert fbody["task"]["status"] == "unverified"

            # 修正内容后重新核验通过
            (tmp_path / "result.txt").write_text("OK", encoding="utf-8")
            latest = client.get(f"/sessions/{sid}").json()["goal"]
            passed = client.post(
                f"/sessions/{sid}/goal/reverify",
                json={"goal_id": latest["id"], "revision": latest["revision"]},
            )
            assert passed.status_code == 200, passed.text
            pbody = passed.json()
            assert pbody["verified"] is True
            assert pbody["task"]["completion_verified"] is True
            assert pbody["task"]["verification_state"] == "verified"
            assert pbody["goal"]["verification"]["state"] == "verified"

            # 已核验通过：再次调用幂等，不推进 revision、不重复写事件
            rev_after = pbody["goal"]["revision"]
            again = client.post(
                f"/sessions/{sid}/goal/reverify",
                json={"goal_id": latest["id"], "revision": rev_after},
            )
            assert again.status_code == 200
            again_body = again.json()
            assert again_body["verified"] is True
            assert again_body["goal"]["revision"] == rev_after
    finally:
        asyncio.run(runtime.close())


def test_cancel_legacy_shape_and_scope_driver_pauses_goal(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime, _ = _runtime(settings, [])
    app = create_app(settings, runtime=runtime)
    try:
        with _test_client(app) as client:
            sid = client.post("/sessions", json={"title": "cancel"}).json()["session_id"]
            _seed_goal(runtime, sid, objective="长任务")

            # 无请求体：保持旧形状 {"cancelled": bool}
            legacy = client.post(f"/sessions/{sid}/cancel")
            assert legacy.status_code == 200
            assert legacy.json() == {"cancelled": False}

            # 带 scope=all：无在途轮次时把 active 目标暂停
            scoped = client.post(
                f"/sessions/{sid}/cancel", json={"scope": "all", "reason": "用户停止"}
            )
            assert scoped.status_code == 200, scoped.text
            body = scoped.json()
            assert body["scope"] == "all"
            assert body["cancelled"] is False
            assert body["driver_inflight"] is False
            assert body["goal_paused"] is True
            assert body["goal"]["phase"] == "paused"
            assert body["approvals_rejected"] == 0
            assert client.get(f"/sessions/{sid}").json()["goal"]["phase"] == "paused"

            # 未知 scope 被请求模型拒绝
            assert (
                client.post(f"/sessions/{sid}/cancel", json={"scope": "bogus"}).status_code == 422
            )
    finally:
        asyncio.run(runtime.close())


# ———————————————————————————— 审批元信息、超时字段与跨会话隔离 ————————————————————————————


def test_approval_metadata_fields_and_cross_session_isolation(tmp_path: Path) -> None:
    settings = _settings(tmp_path, permission=PermissionMode.ASK, driver=True)
    _seed_goal_for_driver(settings, "s_appr_0001")
    runtime, _ = _runtime(
        settings,
        [
            tool_stream([("c1", "write_file", {"path": "out.txt", "content": "approved"})]),
            tool_stream([("c2", "update_goal", {"action": "complete", "revision": 2})]),
            text_stream("写好了"),
        ],
    )
    app = create_app(settings, runtime=runtime)
    try:
        with _test_client(app) as client:
            sid = "s_appr_0001"
            pending = _wait_for(
                lambda: client.get(f"/sessions/{sid}/approvals").json() or None,
                what="pending approval",
            )
            item = pending[0]
            for key in (
                "approval_id",
                "session_id",
                "tool_call_id",
                "tool",
                "arguments",
                "danger",
                "reason",
                "must_confirm",
                "rememberable",
                "requested_at",
                "timeout_at",
            ):
                assert key in item, key
            assert item["session_id"] == sid
            assert item["tool"] == "write_file"
            assert item["tool_call_id"] == "c1"
            assert item["arguments"]["path"] == "out.txt"
            assert item["must_confirm"] is False
            assert item["rememberable"] is True
            assert item["rememberable_known"] is True
            assert item["timeout_at"] > item["requested_at"]

            # 会话详情同时内嵌待审批元信息
            detail = client.get(f"/sessions/{sid}").json()
            assert detail["pending_approvals"][0]["tool_call_id"] == "c1"

            # 跨会话 resolve 被拒绝（不泄露，也不生效）
            other = client.post("/sessions", json={"title": "other"}).json()["session_id"]
            cross = client.post(f"/sessions/{other}/approvals/c1", json={"approved": True})
            assert cross.status_code == 404

            # 正确会话批准
            ok = client.post(f"/sessions/{sid}/approvals/c1", json={"approved": True})
            assert ok.status_code == 200
            _wait_for(
                lambda: (
                    client.get(f"/sessions/{sid}").json()["goal"]["phase"] == "complete" or None
                ),
                what="goal complete",
            )
            assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "approved"

            # 通知历史里记录了审批请求/决定/任务变更，并已完成确认
            hist = client.get("/notices/history").json()
            types = [entry["type"] for entry in hist["items"]]
            assert "task/approval-requested" in types
            assert "task/approval-decided" in types
            requested = next(e for e in hist["items"] if e["type"] == "task/approval-requested")
            decided = next(e for e in hist["items"] if e["type"] == "task/approval-decided")
            assert requested["session_id"] == sid
            assert decided["data"]["approved"] is True
            assert hist["persistent"] is False
            assert hist["last_id"] >= len(hist["items"]) - 1

            ack = client.post("/notices/ack", json={}).json()
            assert ack["acked"] == ack["last_id"]
            assert ack["unread"] == 0
            after = client.get("/notices/history").json()
            assert after["ack_id"] == ack["acked"]
            assert after["unread"] == 0

            # since 增量查询
            tail = client.get("/notices/history", params={"since": hist["last_id"]}).json()
            assert tail["items"] == []
    finally:
        asyncio.run(runtime.close())


def _seed_goal_for_driver(settings: Settings, sid: str) -> None:
    from universal_agent.kernel.clock import SystemClock
    from universal_agent.kernel.ids import SessionId
    from universal_agent.session.log import SessionLog
    from universal_agent.session.store import JsonlStore

    async def go() -> None:
        store = JsonlStore(settings.session_dir)
        log = await SessionLog.create(
            store,
            SystemClock(),
            session_id=SessionId(sid),
            title="approval",
            cwd=str(settings.workspace),
        )
        log.goal_change(
            Goal(id="g1", objective="写文件", phase=GoalPhase.ACTIVE, max_rounds=3),
            operation="create",
            turn=0,
            step=0,
        )
        await log.flush(durable=True)

    asyncio.run(go())


# ———————————————————————————— 会话事件回放白名单与 SSE 补帧 ————————————————————————————


def test_session_events_replay_is_whitelisted_and_sanitized(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime, _ = _runtime(settings, [])
    app = create_app(settings, runtime=runtime)
    secret_system = "TOP-SECRET-SYSTEM-PROMPT"
    secret_dev = "TOP-SECRET-DEVELOPER-BODY"
    try:
        with _test_client(app) as client:
            sid = client.post("/sessions", json={"title": "ev"}).json()["session_id"]

            async def seed() -> None:
                log = await runtime.open_session(sid)
                log.system_message(secret_system)
                log.developer_message(secret_dev, source="test")
                log.user_message("你好")
                log.goal_change(
                    Goal(id="g1", objective="o", phase=GoalPhase.PAUSED, max_rounds=2),
                    operation="pause",
                    turn=0,
                    step=0,
                )
                log.approval_asked(
                    "call-1",
                    "write_file",
                    "high",
                    "需要写文件",
                    {"path": "a.txt", "content": "x", "password": "p@ss", "api_key": "sk-1"},
                )
                await log.flush(durable=True)

            asyncio.run(seed())

            replay = client.get(f"/sessions/{sid}/events", params={"after_seq": -1}).json()
            assert replay["session_id"] == sid
            assert replay["after_seq"] == -1
            assert replay["has_more"] is False
            types = [event["type"] for event in replay["events"]]
            assert "system/message" not in types
            assert "goal/change" in types
            assert "developer/message" in types
            assert "approval/asked" in types
            raw = json.dumps(replay, ensure_ascii=False)
            assert secret_system not in raw
            assert secret_dev not in raw
            # 审批参数里的敏感字段已脱敏
            asked = next(e for e in replay["events"] if e["type"] == "approval/asked")
            assert asked["data"]["arguments"]["password"] == "[REDACTED]"
            assert asked["data"]["arguments"]["api_key"] == "[REDACTED]"
            assert asked["data"]["arguments"]["path"] == "a.txt"

            # after_seq 增量：取最后一个事件的 seq 之后为空
            last_seq = replay["events"][-1]["seq"]
            assert replay["latest_seq"] >= last_seq
            after = client.get(f"/sessions/{sid}/events", params={"after_seq": last_seq}).json()
            assert after["events"] == []

            # limit 截断 → has_more 为真
            limited = client.get(f"/sessions/{sid}/events", params={"limit": 1}).json()
            assert len(limited["events"]) == 1
            assert limited["has_more"] is True

            # SSE 事件流：只发白名单事件，带 id: 行（可断线恢复），不泄露敏感正文
            frames: list[dict[str, Any]] = []
            ids: list[str] = []
            with client.stream(
                "GET",
                f"/sessions/{sid}/events/stream",
                params={"follow": "false", "after_seq": -1},
            ) as response:
                assert response.status_code == 200
                for line in response.iter_lines():
                    if line.startswith("id:"):
                        ids.append(line[3:].strip())
                    elif line.startswith("data:"):
                        payload = line[5:].strip()
                        assert secret_system not in payload and secret_dev not in payload
                        frames.append(json.loads(payload))
            assert frames, "SSE 应至少发出一个事件帧"
            assert all("type" in frame and "data" in frame for frame in frames)
            assert all(frame["type"] != "system/message" for frame in frames)
            assert ids and int(ids[-1]) >= 0

            # Last-Event-ID 断线恢复：从头之后不再重复旧事件
            with client.stream(
                "GET",
                f"/sessions/{sid}/events/stream",
                params={"follow": "false"},
                headers={"Last-Event-ID": str(replay["latest_seq"])},
            ) as resumed:
                assert resumed.status_code == 200
                resumed_frames = [
                    json.loads(line[5:].strip())
                    for line in resumed.iter_lines()
                    if line.startswith("data:")
                ]
            assert resumed_frames == []
    finally:
        asyncio.run(runtime.close())


# ———————————————————————————— 记忆与经历产品化 ————————————————————————————


def test_memory_crud_scope_and_loopback_guard(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime, _ = _runtime(settings, [])
    app = create_app(settings, runtime=runtime)
    try:
        with _test_client(app) as client:
            listing = client.get("/memories")
            assert listing.status_code == 200
            body = listing.json()
            assert body["persistent"] is True
            assert body["storage"] == "memory_file"
            assert body["items"] == []
            assert "global" in body["scopes"] and "workspace" in body["scopes"]

            created = client.post(
                "/memories",
                json={"text": "用户偏好简洁回答", "tags": ["pref"], "kind": "preference"},
            )
            assert created.status_code == 201, created.text
            mem = created.json()["memory"]
            mid = mem["id"]
            assert mem["kind"] == "preference"
            assert mem["text"] == "用户偏好简洁回答"
            assert mem["active"] is True
            assert mem["source"] == "user"

            # 列表与筛选
            listed = client.get("/memories", params={"kind": "preference"}).json()
            assert listed["total"] == 1
            assert listed["items"][0]["id"] == mid
            assert client.get("/memories", params={"kind": "fact"}).json()["total"] == 0
            assert client.get("/memories", params={"kind": "bogus"}).status_code == 400
            assert client.get("/memories", params={"scope": "device:other"}).status_code == 403

            # 详情
            got = client.get(f"/memories/{mid}")
            assert got.status_code == 200
            assert got.json()["memory"]["active"] is True
            assert client.get("/memories/nope").status_code == 404

            # 修改
            patched = client.patch(f"/memories/{mid}", json={"text": "用户偏好简洁、直接的回答"})
            assert patched.status_code == 200
            assert patched.json()["memory"]["text"] == "用户偏好简洁、直接的回答"

            # 作用域：越权作用域 403，非法作用域 400
            forbidden = client.post("/memories", json={"text": "x", "scope": "device:other"})
            assert forbidden.status_code == 403
            assert forbidden.json()["detail"]["code"] == "MEMORY_SCOPE_FORBIDDEN"
            invalid = client.post("/memories", json={"text": "x", "scope": "not a scope!!"})
            assert invalid.status_code == 400
            assert invalid.json()["detail"]["code"] == "MEMORY_INVALID_SCOPE"

            # 删除 → 墓碑；再读 409 已退役；默认列表不可见但 include_inactive 可见
            deleted = client.delete(f"/memories/{mid}")
            assert deleted.status_code == 200
            assert deleted.json() == {"deleted": True, "memory_id": mid, "tombstone": True}
            gone = client.get(f"/memories/{mid}")
            assert gone.status_code == 409
            assert gone.json()["detail"]["code"] == "MEMORY_INACTIVE"
            assert client.get("/memories").json()["total"] == 0
            # 墓碑不回到列表（退役记录移出活动集合），响应如实标注
            inactive = client.get("/memories", params={"include_inactive": True}).json()
            assert inactive["total"] == 0
            assert inactive["include_inactive_applies"] is False

            # 分页参数校验
            assert client.post("/memories", json={"text": ""}).status_code == 422

        # 非回环客户端：读允许，写被拒绝（本机回环限制，不等于身份鉴权）
        remote_app = create_app(settings, runtime=runtime)
        with TestClient(remote_app) as remote:
            assert remote.get("/memories").status_code == 200
            blocked = remote.post("/memories", json={"text": "外部写入"})
            assert blocked.status_code == 403
            assert blocked.json()["detail"]["code"] == "LOCAL_LOOPBACK_ONLY"
    finally:
        asyncio.run(runtime.close())


def test_experience_lifecycle_and_reviews(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime, _ = _runtime(settings, [])
    app = create_app(settings, runtime=runtime)
    try:
        with _test_client(app) as client:
            created = client.post(
                "/experiences",
                json={
                    "text": "写文件后先回读再声明完成",
                    "type": "procedure",
                    "conditions": ["写文件"],
                    "observed": "上次没回读导致核验失败",
                    "inference": "写后回读可避免误报完成",
                    "tags": ["file"],
                },
            )
            assert created.status_code == 201, created.text
            cbody = created.json()
            assert cbody["status"] == "candidate"
            exp = cbody["experience"]
            eid = exp["id"]
            assert exp["kind"] == "experience"
            assert exp["experience"]["type"] == "procedure"
            assert exp["experience"]["status"] == "candidate"

            # 候选经历不参与 search_experiences，但列表可见
            listed = client.get("/experiences").json()
            assert listed["total"] == 1
            assert client.get("/experiences", params={"status": "candidate"}).json()["total"] == 1
            assert client.get("/experiences", params={"status": "confirmed"}).json()["total"] == 0
            assert client.get("/experiences", params={"exp_type": "procedure"}).json()["total"] == 1
            assert client.get("/experiences", params={"status": "bogus"}).status_code == 400
            assert client.get("/experiences", params={"exp_type": "bogus"}).status_code == 400

            # 详情带追溯字段（无来源会话时为空列表，不报错）
            detail = client.get(f"/experiences/{eid}").json()["experience"]
            assert isinstance(detail["trace"], list)
            assert isinstance(detail["origin_sessions"], list)

            # 修改
            patched = client.patch(
                f"/experiences/{eid}", json={"text": "写文件后必须回读校验", "type": "pitfall"}
            )
            assert patched.status_code == 200, patched.text
            assert patched.json()["experience"]["experience"]["type"] == "pitfall"

            # 经历不能走普通记忆接口修改/删除
            conflict = client.patch(f"/memories/{eid}", json={"text": "x"})
            assert conflict.status_code == 400
            assert conflict.json()["detail"]["code"] == "MEMORY_KIND_CONFLICT"
            assert client.delete(f"/memories/{eid}").status_code == 400

            # 确认 → confirmed
            confirmed = client.post(f"/experiences/{eid}/confirm")
            assert confirmed.status_code == 200
            assert confirmed.json()["status"] == "confirmed"
            assert confirmed.json()["experience"]["experience"]["status"] == "confirmed"
            assert client.get("/experiences", params={"status": "confirmed"}).json()["total"] == 1

            # 删除（墓碑）
            deleted = client.delete(f"/experiences/{eid}")
            assert deleted.status_code == 200
            assert deleted.json()["deleted"] is True
            assert client.get("/experiences").json()["total"] == 0

            # 新建后否决
            second = client.post(
                "/experiences",
                json={
                    "text": "临时猜测",
                    "type": "solution",
                    "observed": "偶发",
                    "inference": "不确定",
                },
            )
            assert second.status_code == 201
            eid2 = second.json()["experience"]["id"]
            rejected = client.post(f"/experiences/{eid2}/reject")
            assert rejected.status_code == 200
            assert rejected.json()["status"] == "rejected"

            # 普通记忆不是经历 → 400
            plain = client.post("/memories", json={"text": "事实"}).json()["memory"]["id"]
            not_exp = client.post(f"/experiences/{plain}/confirm")
            assert not_exp.status_code == 400
            assert not_exp.json()["detail"]["code"] == "NOT_AN_EXPERIENCE"

            # 非回环写拒绝
        with TestClient(create_app(settings, runtime=runtime)) as remote:
            assert remote.get("/experiences").status_code == 200
            blocked = remote.post(
                "/experiences",
                json={"text": "x", "type": "solution", "observed": "", "inference": ""},
            )
            assert blocked.status_code == 403
            assert blocked.json()["detail"]["code"] == "LOCAL_LOOPBACK_ONLY"
    finally:
        asyncio.run(runtime.close())


# ———————————————————————————— 提醒 / 作业 ————————————————————————————


def test_reminders_crud_and_jobs_inventory(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime, _ = _runtime(settings, [])
    app = create_app(settings, runtime=runtime)
    try:
        with _test_client(app) as client:
            listed = client.get("/reminders")
            assert listed.status_code == 200, listed.text
            assert listed.json()["items"] == []
            assert listed.json()["persistent"] is True

            created = client.post(
                "/reminders",
                json={"text": "明早提醒我复盘", "due_at": "2099-01-01T00:00:00Z"},
            )
            assert created.status_code == 201, created.text
            reminder = created.json()["reminder"]
            rid = reminder["id"]
            assert reminder["text"] == "明早提醒我复盘"
            assert reminder["done"] is False

            bad = client.post("/reminders", json={"text": "坏时间", "due_at": "not-a-date"})
            assert bad.status_code == 400
            assert bad.json()["detail"]["code"] == "INVALID_DUE_AT"
            missing = client.post("/reminders", json={"text": "无时间"})
            assert missing.status_code == 422

            patched = client.patch(f"/reminders/{rid}", json={"text": "改一下提醒"})
            assert patched.status_code == 200
            assert patched.json()["reminder"]["text"] == "改一下提醒"
            assert client.patch("/reminders/nope", json={"text": "x"}).status_code == 404

            assert client.delete(f"/reminders/{rid}").status_code == 200
            assert client.delete(f"/reminders/{rid}").status_code == 404
            assert client.get("/reminders").json()["items"] == []

            # 提醒变更写入通知历史（schedule/changed）
            hist = client.get("/notices/history").json()
            assert any(e["type"] == "schedule/changed" for e in hist["items"])

            # 作业：本进程执行句柄清单 + 取消不存在的作业
            jobs = client.get("/jobs")
            assert jobs.status_code == 200
            jbody = jobs.json()
            assert jbody["available"] is True
            assert jbody["managed_jobs_available"] is False
            assert jbody["items"] == []
            assert client.post("/jobs/nope/cancel").status_code == 404

            # 提醒写操作的非回环限制
        with TestClient(create_app(settings, runtime=runtime)) as remote:
            blocked = remote.post(
                "/reminders", json={"text": "x", "due_at": "2099-01-01T00:00:00Z"}
            )
            assert blocked.status_code == 403
            assert blocked.json()["detail"]["code"] == "LOCAL_LOOPBACK_ONLY"
    finally:
        asyncio.run(runtime.close())


# ———————————————————————————— 附件上传 / 下载 ————————————————————————————


def test_attachment_upload_download_and_validation(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    runtime, _ = _runtime(settings, [])
    app = create_app(settings, runtime=runtime)
    try:
        with _test_client(app) as client:
            sid = client.post("/sessions", json={"title": "att"}).json()["session_id"]
            uploaded = client.post(
                f"/sessions/{sid}/attachments",
                json={"name": "dot.png", "mime": "image/png", "data_base64": TINY_PNG_B64},
            )
            assert uploaded.status_code == 201, uploaded.text
            body = uploaded.json()
            aid = body["attachment_id"]
            # 附件升级为全格式：哈希命名前缀 att-，保留原 mime，图片走多模态。
            assert aid.startswith("att-") and len(aid) == len("att-") + 16
            assert body["session_id"] == sid
            assert body["mime"] == "image/png"
            assert body["category"] == "image"
            assert body["size"] > 0
            assert body["text_path"] is None
            assert body["multimodal_send"] is True
            assert body["url"] == f"/sessions/{sid}/attachments/{aid}"

            downloaded = client.get(body["url"])
            assert downloaded.status_code == 200
            assert downloaded.headers["content-type"].startswith("image/png")
            assert len(downloaded.content) == body["size"]

            # 非法 base64 / 空内容
            bad = client.post(f"/sessions/{sid}/attachments", json={"data_base64": "!!!not-b64"})
            assert bad.status_code == 400
            assert bad.json()["detail"]["code"] == "ATTACHMENT_INVALID_BASE64"
            empty = client.post(f"/sessions/{sid}/attachments", json={"data_base64": ""})
            assert empty.status_code in (400, 422)
            # 非白名单格式被明确拒绝（不再限定为图片）
            unsupported = client.post(
                f"/sessions/{sid}/attachments",
                json={"name": "bad.exe", "data_base64": base64.b64encode(b"MZ").decode()},
            )
            assert unsupported.status_code == 400
            assert unsupported.json()["detail"]["code"] == "ATTACHMENT_REJECTED"

            # 标识格式与路径穿越防护
            assert client.get(f"/sessions/{sid}/attachments/../../etc/passwd").status_code in (
                400,
                404,
            )
            bad_id = client.get(f"/sessions/{sid}/attachments/not-a-view-id")
            assert bad_id.status_code == 400
            assert bad_id.json()["detail"]["code"] == "INVALID_ATTACHMENT_ID"
            missing = client.get(f"/sessions/{sid}/attachments/view-0000000000000000")
            assert missing.status_code == 404
            assert (
                client.post(
                    "/sessions/nope/attachments", json={"data_base64": TINY_PNG_B64}
                ).status_code
                == 404
            )
    finally:
        asyncio.run(runtime.close())
