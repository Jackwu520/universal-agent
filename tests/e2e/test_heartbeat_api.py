"""TASK-06 后端管理 API 端到端测试（受控时钟 + 脚本化假模型 + 进程内 ASGI 客户端）。

**模拟边界（显式标注）**：本文件通过 `httpx.ASGITransport` 直接驱动 FastAPI 应用并
手动进入 lifespan（不启动真实端口/子进程），使用受控时钟 `_ManualClock`（仅在测试
显式 `advance()` 时前进；不支持 `FrozenClock` 的"sleep 即推进"语义，否则 lifespan
启动的统一调度后台循环会在事件循环空转时自行把时钟推飞）与 `FakeLlm` 脚本化模型，
并将 `scheduler_poll_s` / `event_poll_s` 设为 3600 秒使后台循环在测试中只真实休眠、
由用例显式 `rt.scheduler.tick()` 驱动；验证的是后端 API 契约、用户控制流与心跳
服务/常驻会话的真实接线。真实独立后端进程启停与重启恢复见
`tests/e2e/test_backend_process.py` 的 T06-17 用例。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.interfaces.api.app import create_app
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.security.policy.permission import PermissionMode

START = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
SELECTION = ModelSelection(provider="fake", model="m")


class _ManualClock:
    """受控时钟：只在 `advance()` 时前进；`clock.sleep()` 走真实 asyncio 休眠。

    lifespan 启动的后台调度循环对 `FrozenClock` 会"sleep 即 advance"并空转推进时间，
    导致用例断言漂移；因此这里刻意不继承 `FrozenClock`，让后台循环按真实时间休眠
    （`scheduler_poll_s=3600`），时钟只由用例显式推进、tick 只由用例显式触发。
    """

    def __init__(self, start: datetime | None = None, monotonic_start: float = 1000.0) -> None:
        self._now = start or START
        self._monotonic = monotonic_start

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)
        self._monotonic += seconds


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    data = tmp_path / ".ua"
    base: dict[str, Any] = {
        "workspace": tmp_path,
        "env_file": tmp_path / ".env",
        "data_dir": data,
        "skills_dir": data / "skills",
        "memory_file": data / "memory.jsonl",
        "permission": PermissionMode.ALLOW,
        "task_driver": False,
        "scheduler_poll_s": 3600.0,
        "event_poll_s": 3600.0,
        "heartbeat_enabled": True,
        "heartbeat_min_interval_s": 5.0,
        "heartbeat_max_interval_s": 3600.0,
        "heartbeat_default_interval_s": 10.0,
        "heartbeat_max_check_duration_s": 5.0,
        "heartbeat_max_tokens_per_check": 1000,
        "heartbeat_max_tokens_per_day": 5000,
        "heartbeat_max_checks_per_day": 10,
        "heartbeat_max_concurrent_checks": 1,
        "heartbeat_notification_daily_limit": 2,
        "heartbeat_notification_cooldown_s": 60.0,
        "heartbeat_dnd_start": None,
        "heartbeat_dnd_end": None,
        "heartbeat_timezone": "UTC",
    }
    base.update(overrides)
    return Settings(**base)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _set_script(llm: FakeLlm, items: list[Any]) -> None:
    llm._script[:] = list(items)


def _report_call(
    *,
    outcome: str = "continue",
    summary: str = "已检查",
    suggestion: str | None = None,
    direction: str | None = None,
) -> tuple[str, str, dict[str, Any]]:
    args: dict[str, Any] = {"outcome": outcome, "summary": summary}
    if suggestion is not None:
        args["suggestion"] = suggestion
    if direction is not None:
        args["direction"] = direction
    return ("call_report", "heartbeat_report", args)


def _schedule_call(task_id: str, next_at: datetime, reason: str) -> tuple[str, str, dict[str, Any]]:
    return (
        "call_sched",
        "heartbeat_schedule",
        {"task_id": task_id, "next_at": next_at.isoformat(), "reason": reason},
    )


@asynccontextmanager
async def _client(
    tmp_path: Path,
    *,
    clock: _ManualClock,
    llm: FakeLlm | None = None,
    settings: Settings | None = None,
    client_addr: tuple[str, int] = ("127.0.0.1", 12345),
):
    config = settings or _settings(tmp_path)
    registry = LlmRegistry()
    llm_obj = llm or FakeLlm([])
    registry.register(llm_obj, name="fake", make_default=SELECTION)
    rt = await Runtime.create(config, llm=registry, clock=clock)
    app = create_app(config, runtime=rt)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=client_addr)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=10
        ) as client:
            yield client, rt, llm_obj, config


async def test_heartbeat_api_full_user_control_flow_and_restart(tmp_path: Path) -> None:
    """端到端流程：创建 → 首次检查 → Agent 自约 → 查看原因 → 用户改期 → 旧约失效 →
    重启恢复 → 按新时间继续 → 暂停 → 恢复 → 再执行 → 取消 → 重启不复活。"""
    clock = _ManualClock(START)
    llm = FakeLlm([])
    reserve_at = START + timedelta(seconds=125)
    user_time = START + timedelta(seconds=65)

    async with _client(tmp_path, clock=clock, llm=llm) as (client, rt, _llm, _cfg):
        status_resp = await client.get("/heartbeat/status")
        assert status_resp.status_code == 200
        status = status_resp.json()
        assert status["enabled"] is True
        assert status["tasks"] == {"active": 0, "paused": 0, "cancelled": 0}

        created = await client.post(
            "/heartbeat/tasks",
            json={
                "title": "长期关注日志",
                "objective": "持续关注错误日志变化",
                "exploration_directions": ["检查日志"],
                "schedule_mode": "agent",
                "interval_seconds": 5.0,
            },
        )
        assert created.status_code == 201, created.text
        created_body = created.json()
        task_id = created_body["task"]["task_id"]
        assert created_body["status"] == "active"
        assert created_body["schedule"]["owner"] == "system"
        assert created_body["task"]["next_check_at"] == _iso(START + timedelta(seconds=5))
        assert created_body["config_version"] == 1
        assert created_body["authorization"]["exploration_directions"] == ["检查日志"]

        _set_script(
            llm,
            [
                tool_stream(
                    [
                        _report_call(
                            outcome="suggest",
                            summary="发现日志新异常",
                            suggestion="建议查看错误日志",
                            direction="检查日志",
                        ),
                        _schedule_call(task_id, reserve_at, "基线检查完成后复查"),
                    ]
                ),
                text_stream("本轮检查结束"),
                text_stream("按用户新时间继续检查"),
                text_stream("恢复后的检查"),
            ],
        )
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 2

        detail_resp = await client.get(f"/heartbeat/tasks/{task_id}")
        assert detail_resp.status_code == 200
        detail = detail_resp.json()
        check1 = detail["history"][0]
        assert check1["status"] == "completed"
        assert check1["outcome"] == "suggest"
        assert check1["direction"] == "检查日志"
        assert check1["notification"]["status"] == "emitted"
        assert check1["notification"]["text"] == "建议查看错误日志"
        assert detail["schedule"]["owner"] == "agent"
        assert detail["schedule"]["last_schedule_reason"] == "基线检查完成后复查"
        assert detail["task"]["next_check_at"] == _iso(reserve_at)
        assert detail["schedule"]["schedule_next_fire_at"] == reserve_at.isoformat()
        assert any(
            change["source"] == "agent"
            and change["field"] == "schedule_owner"
            and change["new_value"] == "agent"
            and change["reason"] == "基线检查完成后复查"
            for change in detail["changes"]
        )
        session_id = detail["task"]["session_id"]
        assert session_id is not None
        schedule_id = detail["task"]["schedule_id"]
        schedule_version_before = detail["schedule"]["schedule_version"]

        listed = await client.get("/heartbeat/tasks", params={"status": "active"})
        assert listed.status_code == 200
        assert [item["task"]["task_id"] for item in listed.json()] == [task_id]

        # 用户修改预约时间：用户手动设置优先，旧预约版本失效。
        patched = await client.patch(
            f"/heartbeat/tasks/{task_id}",
            json={"next_check_at": user_time.isoformat(), "reason": "用户改为 65 秒后"},
        )
        assert patched.status_code == 200, patched.text
        patched_body = patched.json()
        assert patched_body["schedule"]["owner"] == "user"
        assert patched_body["task"]["next_check_at"] == _iso(user_time)
        assert patched_body["schedule"]["schedule_next_fire_at"] == user_time.isoformat()
        assert patched_body["config_version"] == 2
        assert patched_body["schedule"]["schedule_version"] == schedule_version_before + 1
        assert patched_body["task"]["schedule_id"] == schedule_id
        assert any(
            change["source"] == "user"
            and change["field"] == "next_check_at"
            and change["new_value"] == user_time.isoformat()
            and change["reason"] == "用户改为 65 秒后"
            for change in patched_body["changes"]
        )

        # 到用户新时间按新计划执行，复用同一主会话。
        clock.advance(60)  # now START+65
        await rt.scheduler.tick()
        assert llm.calls == 3
        detail2 = (await client.get(f"/heartbeat/tasks/{task_id}")).json()
        assert len(detail2["history"]) == 2
        assert detail2["history"][0]["trigger_origin"] == "schedule"
        assert detail2["history"][0]["status"] == "completed"
        assert detail2["task"]["session_id"] == session_id
        assert "session_created" not in detail2["history"][0]["policy_notes"]

        # 暂停：定时不再唤醒。
        paused = await client.post(
            f"/heartbeat/tasks/{task_id}/pause", json={"reason": "用户暂停观察"}
        )
        assert paused.status_code == 200
        assert paused.json()["status"] == "paused"
        assert paused.json()["task"]["next_check_at"] is None
        assert paused.json()["schedule"]["schedule_status"] == "paused"
        clock.advance(30)
        await rt.scheduler.tick()
        assert llm.calls == 3

        # 恢复：用户恢复后重新排程并再执行。
        resumed = await client.post(
            f"/heartbeat/tasks/{task_id}/resume", json={"reason": "用户恢复观察"}
        )
        assert resumed.status_code == 200
        resumed_body = resumed.json()
        assert resumed_body["status"] == "active"
        assert resumed_body["task"]["next_check_at"] == _iso(clock.now() + timedelta(seconds=5))
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 4
        detail3 = (await client.get(f"/heartbeat/tasks/{task_id}")).json()
        assert len(detail3["history"]) == 3
        assert detail3["history"][0]["status"] == "completed"

        # 取消：不再执行，且调度定义被取消。
        cancelled = await client.post(
            f"/heartbeat/tasks/{task_id}/cancel", json={"reason": "用户取消关注"}
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        assert cancelled.json()["task"]["next_check_at"] is None
        assert cancelled.json()["task"]["schedule_id"] is None
        clock.advance(30)
        await rt.scheduler.tick()
        assert llm.calls == 4
        detail4 = (await client.get(f"/heartbeat/tasks/{task_id}")).json()
        assert len(detail4["history"]) == 3

    # 重启：新 Runtime（同 data_dir）+ 新应用，任务/历史保留，取消任务不复活、不调模型。
    clock2 = _ManualClock(clock.now())
    async with _client(tmp_path, clock=clock2) as (client2, rt2, llm2, _cfg2):
        restored = await client2.get(f"/heartbeat/tasks/{task_id}")
        assert restored.status_code == 200
        restored_body = restored.json()
        assert restored_body["status"] == "cancelled"
        assert restored_body["task"]["next_check_at"] is None
        assert len(restored_body["history"]) == 3
        clock2.advance(60)
        await rt2.scheduler.tick()
        assert llm2.calls == 0
        assert len((await client2.get(f"/heartbeat/tasks/{task_id}")).json()["history"]) == 3
        status_after = (await client2.get("/heartbeat/status")).json()
        assert status_after["tasks"] == {"active": 0, "paused": 0, "cancelled": 1}
        missing = await client2.get("/heartbeat/tasks/hb_00000000deadbeef")
        assert missing.status_code == 404
        assert missing.json()["detail"]["code"] == "task_not_found"


async def test_heartbeat_api_run_now_autonomy_and_validation_errors(tmp_path: Path) -> None:
    """API 控制面：立即运行、关闭自主调度、参数校验错误码与状态冲突。"""
    clock = _ManualClock(START)
    llm = FakeLlm([text_stream("立即运行完成")])
    async with _client(tmp_path, clock=clock, llm=llm) as (client, _rt, _llm, _cfg):
        created = await client.post(
            "/heartbeat/tasks",
            json={
                "title": "API 控制任务",
                "objective": "观察",
                "schedule_mode": "fixed",
                "interval_seconds": 5.0,
            },
        )
        assert created.status_code == 201
        task_id = created.json()["task"]["task_id"]

        # 立即运行：产生 manual 检查，不改变既定 next_check_at。
        ran = await client.post(f"/heartbeat/tasks/{task_id}/run-now")
        assert ran.status_code == 200, ran.text
        body = ran.json()
        assert body["check"]["status"] == "completed"
        assert body["check"]["trigger_origin"] == "manual"
        assert body["task"]["task"]["next_check_at"] == _iso(START + timedelta(seconds=5))

        # 关闭 Agent 自主调度。
        autonomy = await client.post(
            f"/heartbeat/tasks/{task_id}/autonomy",
            json={"enabled": False, "reason": "用户关闭自主调度"},
        )
        assert autonomy.status_code == 200
        assert autonomy.json()["task"]["agent_schedule_allowed"] is False

        # 修改通知偏好为摘要模式。
        pref = await client.patch(
            f"/heartbeat/tasks/{task_id}", json={"notification": {"mode": "digest"}}
        )
        assert pref.status_code == 200
        assert pref.json()["notification"]["preference"]["mode"] == "digest"

        bad_interval = await client.patch(
            f"/heartbeat/tasks/{task_id}", json={"interval_seconds": 1.0}
        )
        assert bad_interval.status_code == 400
        assert bad_interval.json()["detail"]["code"] == "interval_too_small"

        past = await client.patch(
            f"/heartbeat/tasks/{task_id}", json={"next_check_at": "2020-01-01T00:00:00Z"}
        )
        assert past.status_code == 400
        assert past.json()["detail"]["code"] == "next_check_in_past"

        bad_time = await client.patch(
            f"/heartbeat/tasks/{task_id}", json={"next_check_at": "not-a-time"}
        )
        assert bad_time.status_code == 400
        assert bad_time.json()["detail"]["code"] == "invalid_next_check_at"

        bad_mode = await client.patch(
            f"/heartbeat/tasks/{task_id}", json={"schedule_mode": "weird"}
        )
        assert bad_mode.status_code == 400
        assert bad_mode.json()["detail"]["code"] == "invalid_request"

        bad_create_mode = await client.post(
            "/heartbeat/tasks",
            json={"title": "坏模式", "objective": "x", "schedule_mode": "weird"},
        )
        assert bad_create_mode.status_code == 400
        assert bad_create_mode.json()["detail"]["code"] == "invalid_request"

        over_budget = await client.post(
            "/heartbeat/tasks",
            json={
                "title": "超预算",
                "objective": "x",
                "budget": {"max_checks_per_day": 999},
            },
        )
        assert over_budget.status_code == 400
        assert over_budget.json()["detail"]["code"] == "budget_exceeds_global"

        bad_budget = await client.post(
            "/heartbeat/tasks",
            json={"title": "坏预算", "objective": "x", "budget": {"max_checks_per_day": "xx"}},
        )
        assert bad_budget.status_code == 400
        assert bad_budget.json()["detail"]["code"] == "invalid_budget"

        paused = await client.post(f"/heartbeat/tasks/{task_id}/pause", json={})
        assert paused.status_code == 200
        conflict = await client.post(f"/heartbeat/tasks/{task_id}/run-now")
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "task_not_active"

        resumed = await client.post(f"/heartbeat/tasks/{task_id}/resume", json={})
        assert resumed.status_code == 200

        unknown_patch = await client.patch(
            "/heartbeat/tasks/hb_00000000deadbeef", json={"title": "x"}
        )
        assert unknown_patch.status_code == 404
        unknown_pause = await client.post("/heartbeat/tasks/hb_00000000deadbeef/pause", json={})
        assert unknown_pause.status_code == 404


async def test_heartbeat_api_requires_loopback_client(tmp_path: Path) -> None:
    """管理 API 与既有敏感控制面一致：非回环来源 403，回环来源放行。"""
    clock = _ManualClock(START)
    async with _client(tmp_path, clock=clock, client_addr=("10.0.0.5", 50000)) as (
        client,
        _rt,
        _llm,
        _cfg,
    ):
        remote = await client.get("/heartbeat/status")
        assert remote.status_code == 403
        assert remote.json()["detail"]["code"] == "LOCAL_LOOPBACK_ONLY"
        remote_create = await client.post(
            "/heartbeat/tasks", json={"title": "远程创建", "objective": "x"}
        )
        assert remote_create.status_code == 403


async def test_heartbeat_api_unavailable_when_service_not_configured(tmp_path: Path) -> None:
    """Runtime 未装配心跳服务时，管理 API 返回明确 503 而非 500。"""
    clock = _ManualClock(START)
    settings = _settings(tmp_path)
    registry = LlmRegistry()
    registry.register(FakeLlm([]), name="fake", make_default=SELECTION)
    rt = await Runtime.create(settings, llm=registry, clock=clock)
    rt.heartbeat = None
    app = create_app(settings, runtime=rt)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/heartbeat/status")
            assert response.status_code == 503
            assert response.json()["detail"]["code"] == "heartbeat_unavailable"


async def test_heartbeat_api_first_check_timeout_binds_session_and_reuses(tmp_path: Path) -> None:
    """API 宿主（_HeartbeatApiRunner）：首次检查超时前已绑定主会话，重试与重启复用。"""
    clock = _ManualClock(START)
    settings = _settings(tmp_path, heartbeat_max_check_duration_s=0.15)
    llm = FakeLlm([text_stream("首次挂起"), text_stream("第二次完成")], delay=30.0)
    async with _client(tmp_path, clock=clock, llm=llm, settings=settings) as (client, _rt, _l, _c):
        created = await client.post(
            "/heartbeat/tasks",
            json={
                "title": "API 首次超时绑定",
                "objective": "观察",
                "schedule_mode": "agent",
                "interval_seconds": 5.0,
            },
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["task"]["task_id"]

        first = await client.post(f"/heartbeat/tasks/{task_id}/run-now")
        assert first.status_code == 200, first.text
        first_body = first.json()
        assert first_body["check"]["status"] == "timeout"
        assert "session_created" in first_body["check"]["policy_notes"]
        session_id = first_body["task"]["task"]["session_id"]
        assert session_id is not None, "API 宿主必须在模型执行前绑定主会话"
        session_dirs = [child for child in settings.session_dir.iterdir() if child.is_dir()]
        assert len(session_dirs) == 1
        assert session_dirs[0].name == session_id

        llm._delay = 0.0
        second = await client.post(f"/heartbeat/tasks/{task_id}/run-now")
        assert second.status_code == 200, second.text
        second_body = second.json()
        assert second_body["check"]["status"] == "completed"
        assert "session_created" not in second_body["check"]["policy_notes"]
        assert second_body["task"]["task"]["session_id"] == session_id
        assert len([c for c in settings.session_dir.iterdir() if c.is_dir()]) == 1

    # 重启（新 Runtime + 新应用，同 data_dir）：复用持久化的主会话，不再新建。
    clock2 = _ManualClock(clock.now())
    llm2 = FakeLlm([text_stream("重启后完成")])
    async with _client(tmp_path, clock=clock2, llm=llm2, settings=settings) as (
        client2,
        _rt2,
        _l2,
        _c2,
    ):
        detail = (await client2.get(f"/heartbeat/tasks/{task_id}")).json()
        assert detail["task"]["session_id"] == session_id
        third = await client2.post(f"/heartbeat/tasks/{task_id}/run-now")
        assert third.status_code == 200, third.text
        third_body = third.json()
        assert third_body["check"]["status"] == "completed"
        assert third_body["task"]["task"]["session_id"] == session_id
        assert "session_created" not in third_body["check"]["policy_notes"]
        assert llm2.calls == 1
        assert len([c for c in settings.session_dir.iterdir() if c.is_dir()]) == 1


async def test_heartbeat_api_yields_while_user_message_turn_is_running(tmp_path: Path) -> None:
    """API 交互探针：用户消息回合进行中，到期的后台心跳按 dynamic 策略让位（不调模型）。"""
    clock = _ManualClock(START)
    llm = FakeLlm([text_stream("用户消息的较长回复" * 4), text_stream("心跳不应执行")], delay=0.02)
    async with _client(tmp_path, clock=clock, llm=llm) as (client, rt, _llm, _cfg):
        created_session = await client.post("/sessions", json={"title": "用户实时会话"})
        assert created_session.status_code == 200
        session_id = created_session.json()["session_id"]

        created_task = await client.post(
            "/heartbeat/tasks",
            json={
                "title": "用户交互让位",
                "objective": "观察",
                "schedule_mode": "fixed",
                "interval_seconds": 5.0,
            },
        )
        assert created_task.status_code == 201
        task_id = created_task.json()["task"]["task_id"]
        clock.advance(5)

        user_request = asyncio.create_task(
            client.post(f"/sessions/{session_id}/messages", json={"text": "你好"})
        )
        for _ in range(400):
            if llm.requests:
                break
            await asyncio.sleep(0.005)
        assert llm.requests, "用户回合应已开始调用模型"
        await rt.scheduler.tick()
        response = await user_request
        assert response.status_code == 200, response.text
        assert llm.calls == 1, "用户交互期间心跳不得额外调用模型"

        detail = (await client.get(f"/heartbeat/tasks/{task_id}")).json()
        record = detail["history"][0]
        assert record["status"] == "skipped"
        assert record["reason"] == "resource_yield"
        assert detail["task"]["next_check_at"] == _iso(START + timedelta(seconds=10))
