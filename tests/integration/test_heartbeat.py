"""TASK-06 心跳周期主动认知检查：服务层集成测试（T06-01..T06-16 + T06-18 回归由既有套件覆盖）。

**模拟边界（显式标注）**：本文件使用受控时钟 `FrozenClock`、脚本化假模型 `FakeLlm`
与注入的假执行宿主（`SlowRunner`/`HangingRunner` 等）驱动确定性场景；不访问真实 LLM、
不发真实网络请求。真实独立后端进程启停/重启恢复见 `tests/e2e/test_backend_process.py`
的 T06-17 用例，HTTP 控制面见 `tests/e2e/test_heartbeat_api.py`。

覆盖：
- T06-01 无任务持续运行零模型调用、禁用配置零触发；
- T06-02 固定间隔触发；T06-03 空闲模式让位；T06-04 Agent 自主预约下次；
- T06-05 事件 + 定时共存不重复处理、最小间隔跳过补排；T06-06 用户修改使旧预约失效；
- T06-07 暂停/恢复/取消/立即运行、用户暂停优先；T06-08 服务重启保留任务/计划/历史；
- T06-09 同一任务多次检查复用同一主会话；T06-10 任务间会话/历史/用量隔离；
- T06-11 未授权方向被拒绝；T06-12 模型不能借调度参数扩权/扩预算；
- T06-13 交互时后台按策略让位；T06-14 Token/时间/并发/频率上限；
- T06-15 超时/无效输出/非法预约时间安全处理；T06-16 通知意图 DND/冷却/日限/模式。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.intelligence.contracts.types import Usage
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.runtime.heartbeat.contracts import (
    HeartbeatBudget,
    HeartbeatCheckRequest,
    HeartbeatRunResult,
    HeartbeatTaskStatus,
    ResourcePolicy,
    ScheduleOwner,
)
from universal_agent.agent.runtime.heartbeat.service import HeartbeatError
from universal_agent.extensions.capabilities.tools.definitions.heartbeat import (
    HeartbeatReportArgs,
    HeartbeatScheduleArgs,
    build_heartbeat_tools,
)
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.configuration.config import Settings
from universal_agent.platform.events import ExternalEvent, TriggerRule
from universal_agent.platform.infrastructure.scheduler.contracts import (
    EVENT_NOTICE,
    ScheduleKind,
    TriggerOrigin,
    TriggerReason,
    TriggerRecord,
    TriggerStatus,
)
from universal_agent.security.policy.permission import PermissionMode

START = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
SELECTION = ModelSelection(provider="fake", model="m")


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


@asynccontextmanager
async def _runtime(tmp_path: Path, *, clock: FrozenClock, settings: Settings | None = None):
    config = settings or _settings(tmp_path)
    registry = LlmRegistry()
    llm = FakeLlm([])
    registry.register(llm, name="fake", make_default=SELECTION)
    rt = await Runtime.create(config, llm=registry, clock=clock)
    try:
        yield rt, llm, config
    finally:
        await rt.close()


def _report_call(
    call_id: str = "call_report",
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
    return (call_id, "heartbeat_report", args)


def _schedule_call(
    task_id: str, next_at: datetime, reason: str = "按计划复查", *, call_id: str = "call_sched"
) -> tuple[str, str, dict[str, Any]]:
    return (
        call_id,
        "heartbeat_schedule",
        {"task_id": task_id, "next_at": next_at.isoformat(), "reason": reason},
    )


def _set_script(llm: FakeLlm, items: list[Any]) -> None:
    llm._script[:] = list(items)


def _iso(value: datetime) -> str:
    """模型 `model_dump(mode="json")` 对 UTC 时间输出 `Z` 后缀。"""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _session_dirs(settings: Settings) -> list[Path]:
    root = settings.session_dir
    if not root.exists():
        return []
    return [path for path in root.iterdir() if path.is_dir()]


def _session_text(settings: Settings, session_id: str) -> str:
    path = settings.session_dir / session_id / "session.jsonl"
    return path.read_text(encoding="utf-8")


def _suggest_script(text: str) -> list[Any]:
    return [
        tool_stream([_report_call(outcome="suggest", summary="值得关注", suggestion=text)]),
        text_stream("本轮完成"),
    ]


# ---------------------------------------------------------------- T06-01


async def test_t06_01_continuous_runtime_without_tasks_makes_zero_model_calls(
    tmp_path: Path,
) -> None:
    """T06-01：没有任何长期任务时，调度器持续空转不调用模型。"""
    clock = FrozenClock(START)
    async with _runtime(tmp_path, clock=clock) as (rt, llm, _settings_obj):
        for _ in range(5):
            clock.advance(300)
            await rt.scheduler.tick()
        assert llm.calls == 0
        status = rt.heartbeat.status()
        assert status["tasks"] == {"active": 0, "paused": 0, "cancelled": 0}
        assert status["inflight_checks"] == 0
        assert rt.heartbeat.list_tasks() == []


async def test_t06_01_disabled_heartbeat_never_wakes_model(tmp_path: Path) -> None:
    """T06-01 / 安全边界：全局关闭后即使有定时任务也不触发检查、不调模型。"""
    clock = FrozenClock(START)
    settings = _settings(tmp_path, heartbeat_enabled=False)
    async with _runtime(tmp_path, clock=clock, settings=settings) as (rt, llm, _cfg):
        task = await rt.heartbeat.create_task(
            title="关闭时创建", objective="观察", schedule_mode="fixed", interval_seconds=5.0
        )
        for _ in range(3):
            clock.advance(10)
            await rt.scheduler.tick()
        assert llm.calls == 0
        assert rt.heartbeat.describe_task(task.task_id)["history"] == []
        with pytest.raises(HeartbeatError) as exc:
            await rt.heartbeat.run_now(task.task_id)
        assert exc.value.code == "heartbeat_disabled"


# ---------------------------------------------------------------- T06-02 / T06-09


async def test_t06_02_fixed_interval_triggers_and_reuses_same_session(tmp_path: Path) -> None:
    """T06-02 固定间隔触发 + T06-09 同一长期任务多次检查复用同一主会话。"""
    clock = FrozenClock(START)
    async with _runtime(tmp_path, clock=clock) as (rt, llm, settings):
        _set_script(llm, [text_stream("第一轮检查完成"), text_stream("第二轮检查完成")])
        task = await rt.heartbeat.create_task(
            title="固定间隔关注",
            objective="持续观察目标进展",
            schedule_mode="fixed",
            interval_seconds=5.0,
        )
        assert task.schedule_owner is ScheduleOwner.SYSTEM
        assert task.next_check_at == START + timedelta(seconds=5)

        await rt.scheduler.tick()
        assert llm.calls == 0, "未到期的任务不能触发模型"

        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 1
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert len(detail["history"]) == 1
        first = detail["history"][0]
        assert first["status"] == "completed"
        assert first["outcome"] == "continue"
        assert first["trigger_origin"] == "schedule"
        assert "session_created" in first["policy_notes"]
        session_id = detail["task"]["session_id"]
        assert session_id is not None
        assert detail["task"]["next_check_at"] == _iso(START + timedelta(seconds=10))
        assert len(_session_dirs(settings)) == 1

        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 2
        detail2 = rt.heartbeat.describe_task(task.task_id)
        assert detail2 is not None
        assert len(detail2["history"]) == 2
        second = detail2["history"][0]
        assert second["status"] == "completed"
        assert second["trigger_origin"] == "schedule"
        assert "session_created" not in second["policy_notes"]
        assert detail2["task"]["session_id"] == session_id, "后续检查必须复用同一主会话"
        assert len(_session_dirs(settings)) == 1, "不得为每次心跳新开会话"
        raw = _session_text(settings, session_id)
        assert raw.count('"developer/message"') == 2, "两次检查指令应落在同一主会话事件流"
        assert "第一轮检查完成" in raw and "第二轮检查完成" in raw


# ---------------------------------------------------------------- T06-03


async def test_t06_03_idle_mode_skips_when_user_is_interacting(tmp_path: Path) -> None:
    """T06-03 空闲时执行：用户交互期间 idle 模式跳过本次并在空闲后恢复。"""
    clock = FrozenClock(START)
    state = {"busy": True}
    async with _runtime(tmp_path, clock=clock) as (rt, llm, _settings_obj):
        rt.heartbeat.set_interaction_probe(lambda _sid: state["busy"])
        _set_script(llm, [text_stream("空闲后执行检查")])
        task = await rt.heartbeat.create_task(
            title="空闲检查", objective="用户空闲时再看", schedule_mode="idle", interval_seconds=5.0
        )
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 0
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        record = detail["history"][0]
        assert record["status"] == "skipped"
        assert record["reason"] == "idle_busy"
        assert detail["task"]["next_check_at"] == _iso(START + timedelta(seconds=10))
        assert detail["schedule"]["schedule_status"] == "active"

        state["busy"] = False
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 1
        detail2 = rt.heartbeat.describe_task(task.task_id)
        assert detail2 is not None
        assert detail2["history"][0]["status"] == "completed"


# ---------------------------------------------------------------- T06-04


async def test_t06_04_agent_self_schedules_next_check_and_records_reason(tmp_path: Path) -> None:
    """T06-04 Agent 自主预约下次检查时间：时间/归属/原因/变更记录全部落盘并生效。"""
    clock = FrozenClock(START)
    async with _runtime(tmp_path, clock=clock) as (rt, llm, _settings_obj):
        task = await rt.heartbeat.create_task(
            title="自主复查",
            objective="跟踪日志",
            exploration_directions=["检查日志"],
            schedule_mode="agent",
            interval_seconds=10.0,
        )
        reserve_at = START + timedelta(seconds=130)
        _set_script(
            llm,
            [
                tool_stream(
                    [
                        _report_call(
                            outcome="continue",
                            summary="日志正常",
                            direction="检查日志",
                        ),
                        _schedule_call(task.task_id, reserve_at, "先做一次基线检查后复查"),
                    ]
                ),
                text_stream("已安排"),
                text_stream("到点继续检查"),
            ],
        )
        clock.advance(10)
        await rt.scheduler.tick()
        assert llm.calls == 2
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        record = detail["history"][0]
        assert record["status"] == "completed"
        assert record["outcome"] == "continue"
        assert record["direction"] == "检查日志"
        assert detail["schedule"]["owner"] == "agent"
        assert detail["schedule"]["last_schedule_reason"] == "先做一次基线检查后复查"
        assert detail["task"]["schedule_owner"] == "agent"
        assert detail["task"]["next_check_at"] == _iso(reserve_at)
        assert detail["schedule"]["schedule_next_fire_at"] == reserve_at.isoformat()
        assert record["next_check_at"] == _iso(reserve_at)
        assert any(
            change["source"] == "agent"
            and change["field"] == "schedule_owner"
            and change["old_value"] == "system"
            and change["new_value"] == "agent"
            and change["reason"] == "先做一次基线检查后复查"
            for change in detail["changes"]
        )

        # 原始默认间隔（10s）到点时不再触发：Agent 预约时间被尊重。
        clock.advance(100)  # now START+110
        await rt.scheduler.tick()
        assert llm.calls == 2
        clock.advance(20)  # now START+130
        await rt.scheduler.tick()
        assert llm.calls == 3
        detail2 = rt.heartbeat.describe_task(task.task_id)
        assert detail2 is not None
        assert len(detail2["history"]) == 2
        assert detail2["history"][0]["status"] == "completed"
        assert detail2["task"]["session_id"] == detail["task"]["session_id"]


# ---------------------------------------------------------------- T06-05


async def test_t06_05_event_and_schedule_coexist_without_duplicate_check(tmp_path: Path) -> None:
    """T06-05 事件与定时共存：事件检查后定时到期落在最小间隔内被跳过并补排，不重复调模型。"""
    clock = FrozenClock(START)
    settings = _settings(
        tmp_path,
        heartbeat_min_interval_s=60.0,
        heartbeat_default_interval_s=60.0,
    )
    async with _runtime(tmp_path, clock=clock, settings=settings) as (rt, llm, _cfg):
        _set_script(llm, [text_stream("事件触发的检查"), text_stream("补排后的定时检查")])
        task = await rt.heartbeat.create_task(
            title="事件与定时共存",
            objective="关注设备离线",
            schedule_mode="combined",
            interval_seconds=60.0,
        )
        assert task.next_check_at == START + timedelta(seconds=60)

        rule = TriggerRule(
            id="rule_hb_offline",
            event_types=("device.offline",),
            intent="heartbeat_check",
            intent_payload={"heartbeat_task_id": task.task_id},
            created_at=START,
            updated_at=START,
        )
        rt.events.add_rule(rule)

        # 先等到定时前 5 秒收到外部事件（受控事件：直接 publish）。
        clock.advance(55)
        event = ExternalEvent(
            event_id="evt_hb_offline_1",
            event_type="device.offline",
            source="test.sensor",
            subject="sensor.demo",
            occurred_at=clock.now(),
            received_at=clock.now(),
            scope="local",
            payload={"available": False},
        )
        published = await rt.events.publish(event)
        assert published.created is True
        assert await rt.events.tick() == 1
        await rt.scheduler.tick()
        assert llm.calls == 1, "事件触发检查执行一次"
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert len(detail["history"]) == 1
        assert detail["history"][0]["trigger_origin"] == "event"
        assert detail["history"][0]["status"] == "completed"
        assert detail["task"]["next_check_at"] == _iso(START + timedelta(seconds=60))

        # 5 秒后定时 08:01:00 到期：距上次检查仅 5s < min_interval 60s → 跳过且补排下一次。
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 1, "最小间隔内不得重复调用模型"
        detail2 = rt.heartbeat.describe_task(task.task_id)
        assert detail2 is not None
        assert len(detail2["history"]) == 1, "被跳过的重复触发不产生检查记录"
        assert detail2["task"]["next_check_at"] == _iso(START + timedelta(seconds=120))
        assert detail2["schedule"]["schedule_status"] == "active"
        assert (
            detail2["schedule"]["schedule_next_fire_at"]
            == (START + timedelta(seconds=120)).isoformat()
        )

        clock.advance(60)
        await rt.scheduler.tick()
        assert llm.calls == 2, "补排的定时检查必须继续生效"
        detail3 = rt.heartbeat.describe_task(task.task_id)
        assert detail3 is not None
        assert len(detail3["history"]) == 2
        assert detail3["history"][0]["trigger_origin"] == "schedule"


async def test_t06_05_unclaimed_event_still_falls_back_to_proactive(tmp_path: Path) -> None:
    """T06-18 兼容：未绑定心跳任务的事件触发仍委托既有 ProactiveEngine（不抢消费）。"""
    clock = FrozenClock(START)
    async with _runtime(tmp_path, clock=clock) as (rt, llm, _cfg):
        assert rt.proactive is not None
        rule = TriggerRule(
            id="rule_unclaimed",
            event_types=("device.offline",),
            intent="notify_device_offline",
            created_at=START,
            updated_at=START,
        )
        rt.events.add_rule(rule)
        event = ExternalEvent(
            event_id="evt_unclaimed_1",
            event_type="device.offline",
            source="test.sensor",
            subject="sensor.demo",
            occurred_at=START,
            received_at=START,
            scope="local",
            payload={"available": False},
        )
        await rt.events.publish(event)
        assert await rt.events.tick() == 1
        await rt.scheduler.tick()
        triggers = rt.scheduler.list_triggers(origin=TriggerOrigin.EVENT)
        assert len(triggers) == 1
        assert triggers[0].status is TriggerStatus.PROCESSED
        assert "decision:" in (triggers[0].detail or "")
        assert llm.calls == 0, "规则路径不调用模型"


# ---------------------------------------------------------------- T06-06


async def test_t06_18_proactive_disabled_event_pending_until_heartbeat_event_task(
    tmp_path: Path,
) -> None:
    """T06-18 兼容回归：Proactive 关闭时未绑定事件触发保持 PENDING（TASK-04 契约），
    EVENT 型心跳任务创建后才按需接管事件消费者并完成事件触发检查。"""
    clock = FrozenClock(START)
    dir_a = tmp_path / "a"
    dir_a.mkdir()
    settings_a = _settings(dir_a, proactive_enabled=False)
    async with _runtime(dir_a, clock=clock, settings=settings_a) as (rt, llm, _cfg):
        assert rt.proactive is None
        rt.events.add_rule(
            TriggerRule(
                id="rule_unclaimed_no_proactive",
                event_types=("device.offline",),
                intent="notify",
                created_at=START,
                updated_at=START,
            )
        )
        await rt.events.publish(
            ExternalEvent(
                event_id="evt_no_proactive",
                event_type="device.offline",
                source="test.sensor",
                subject="sensor.demo",
                occurred_at=START,
                received_at=START,
                scope="local",
                payload={"available": False},
            )
        )
        assert await rt.events.tick() == 1
        await rt.scheduler.tick()
        triggers = rt.scheduler.list_triggers(origin=TriggerOrigin.EVENT)
        assert len(triggers) == 1
        assert triggers[0].status is TriggerStatus.PENDING
        assert llm.calls == 0

    dir_b = tmp_path / "b"
    dir_b.mkdir()
    settings_b = _settings(dir_b, proactive_enabled=False)
    async with _runtime(dir_b, clock=clock, settings=settings_b) as (rt, llm, _cfg):
        _set_script(llm, [text_stream("事件触发的心跳检查")])
        task = await rt.heartbeat.create_task(
            title="事件型心跳",
            objective="关注设备离线事件",
            exploration_directions=["检查"],
            schedule_mode="event",
        )
        rt.events.add_rule(
            TriggerRule(
                id="rule_bound_event",
                event_types=("device.offline",),
                intent="heartbeat_check",
                intent_payload={"heartbeat_task_id": task.task_id},
                created_at=START,
                updated_at=START,
            )
        )
        await rt.events.publish(
            ExternalEvent(
                event_id="evt_bound_event",
                event_type="device.offline",
                source="test.sensor",
                subject="sensor.demo",
                occurred_at=START,
                received_at=START,
                scope="local",
                payload={"available": False},
            )
        )
        assert await rt.events.tick() == 1
        await rt.scheduler.tick()
        triggers = rt.scheduler.list_triggers(origin=TriggerOrigin.EVENT)
        assert len(triggers) == 1
        assert triggers[0].status is TriggerStatus.PROCESSED
        assert (triggers[0].detail or "").startswith("check:completed:")
        assert llm.calls == 1
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["history"][0]["status"] == "completed"
        assert detail["history"][0]["trigger_origin"] == "event"


# ---------------------------------------------------------------- T06-06


async def test_t06_06_user_override_wins_and_old_reservation_is_stale(tmp_path: Path) -> None:
    """T06-06 用户修改 Agent 预约时间 → 用户优先、旧预约失效（旧版本触发被取消）。"""
    clock = FrozenClock(START)
    async with _runtime(tmp_path, clock=clock) as (rt, llm, _settings_obj):
        task = await rt.heartbeat.create_task(
            title="用户优先",
            objective="跟踪任务",
            schedule_mode="agent",
            interval_seconds=10.0,
        )
        agent_reserve = START + timedelta(seconds=130)
        _set_script(
            llm,
            [
                tool_stream(
                    [
                        _report_call(),
                        _schedule_call(task.task_id, agent_reserve, "Agent 想晚点再看"),
                    ]
                ),
                text_stream("完成"),
                text_stream("用户新时间到点检查"),
            ],
        )
        clock.advance(10)
        await rt.scheduler.tick()
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["schedule"]["owner"] == "agent"
        assert detail["task"]["next_check_at"] == _iso(agent_reserve)
        old_schedule_id = detail["task"]["schedule_id"]
        old_schedule_version = detail["schedule"]["schedule_version"]
        old_config_version = detail["config_version"]
        history_before = len(detail["history"])
        calls_before = llm.calls

        user_time = START + timedelta(seconds=70)
        updated = await rt.heartbeat.update_task(
            task.task_id, next_check_at=user_time, reason="用户改成 70 秒后"
        )
        assert updated.schedule_owner is ScheduleOwner.USER
        assert updated.next_check_at == user_time
        assert updated.config_version == old_config_version + 1
        detail2 = rt.heartbeat.describe_task(task.task_id)
        assert detail2 is not None
        assert detail2["schedule"]["owner"] == "user"
        assert detail2["schedule"]["schedule_next_fire_at"] == user_time.isoformat()
        assert detail2["schedule"]["schedule_version"] == old_schedule_version + 1
        assert detail2["task"]["schedule_id"] == old_schedule_id
        assert any(
            change["field"] == "next_check_at"
            and change["source"] == "user"
            and change["old_value"] == agent_reserve.isoformat()
            and change["new_value"] == user_time.isoformat()
            for change in detail2["changes"]
        )

        # 旧版本（Agent 预约时的 config_version / 旧调度版本）触发即使迟到也必须失效。
        stale_trigger = TriggerRecord(
            id="trg_stale_old_reservation",
            dedupe_key="dedupe_stale_old_reservation",
            origin=TriggerOrigin.SCHEDULE,
            schedule_id=old_schedule_id,
            schedule_version=old_schedule_version,
            schedule_kind=ScheduleKind.HEARTBEAT,
            trigger_reason=TriggerReason.SCHEDULED,
            scheduled_for=agent_reserve,
            fired_at=agent_reserve,
            scope="local",
            payload={
                "heartbeat_task_id": task.task_id,
                "task_id": task.task_id,
                "config_version": old_config_version,
                "reason": "Agent 想晚点再看",
            },
        )
        outcome = await rt.heartbeat.consume(stale_trigger)
        assert outcome == (TriggerStatus.CANCELLED, "stale_config_version")
        assert llm.calls == calls_before

        # 到用户设定的新时间才执行。
        clock.advance(60)  # now START+70
        await rt.scheduler.tick()
        assert llm.calls == calls_before + 1
        detail3 = rt.heartbeat.describe_task(task.task_id)
        assert detail3 is not None
        assert len(detail3["history"]) == history_before + 1
        assert detail3["history"][0]["status"] == "completed"
        assert detail3["history"][0]["trigger_origin"] == "schedule"


# ---------------------------------------------------------------- T06-07


async def test_t06_07_pause_resume_cancel_run_now_and_user_pause_priority(tmp_path: Path) -> None:
    """T06-07 用户暂停/恢复/取消/立即运行；Agent 不得恢复用户暂停的任务。"""
    clock = FrozenClock(START)
    async with _runtime(tmp_path, clock=clock) as (rt, llm, _settings_obj):
        _set_script(llm, [text_stream("立即运行"), text_stream("恢复后的定时检查")])
        task = await rt.heartbeat.create_task(
            title="生命周期控制", objective="观察", schedule_mode="fixed", interval_seconds=5.0
        )
        paused = await rt.heartbeat.pause_task(task.task_id, actor="user", reason="用户暂停")
        assert paused.status is HeartbeatTaskStatus.PAUSED
        assert paused.next_check_at is None
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["schedule"]["schedule_status"] == "paused"

        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 0, "暂停后定时不再唤醒"

        with pytest.raises(HeartbeatError) as exc:
            await rt.heartbeat.resume_task(task.task_id, actor="agent")
        assert exc.value.code == "agent_cannot_resume_user_paused_task"
        with pytest.raises(HeartbeatError) as exc2:
            await rt.heartbeat.run_now(task.task_id)
        assert exc2.value.code == "task_not_active"

        resumed = await rt.heartbeat.resume_task(task.task_id, actor="user", reason="用户恢复")
        assert resumed.status is HeartbeatTaskStatus.ACTIVE
        assert resumed.next_check_at == START + timedelta(seconds=10)
        assert resumed.schedule_owner is ScheduleOwner.SYSTEM

        # 立即运行一次：不改变既定下一次调度计划。
        record = await rt.heartbeat.run_now(task.task_id, actor="user")
        assert record.status.value == "completed"
        assert record.trigger_origin == "manual"
        assert llm.calls == 1
        detail_after_run = rt.heartbeat.describe_task(task.task_id)
        assert detail_after_run is not None
        assert detail_after_run["task"]["next_check_at"] == _iso(START + timedelta(seconds=10))

        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 2
        detail_after_due = rt.heartbeat.describe_task(task.task_id)
        assert detail_after_due is not None
        assert len(detail_after_due["history"]) == 2
        assert detail_after_due["history"][0]["trigger_origin"] == "schedule"

        schedule_before_cancel = (
            rt.heartbeat.describe_task(task.task_id)["task"]["schedule_id"]  # type: ignore[index]
        )
        cancelled = await rt.heartbeat.cancel_task(task.task_id, actor="user", reason="用户取消")
        assert cancelled.status is HeartbeatTaskStatus.CANCELLED
        assert cancelled.next_check_at is None
        assert cancelled.schedule_id is None
        detail_cancelled = rt.heartbeat.describe_task(task.task_id)
        assert detail_cancelled is not None
        assert detail_cancelled["schedule"]["schedule_status"] is None
        old_schedule = rt.scheduler.get_schedule(schedule_before_cancel)
        assert old_schedule is not None and old_schedule.status.value == "cancelled"
        clock.advance(30)
        await rt.scheduler.tick()
        assert llm.calls == 2, "取消后不再有定时检查"
        with pytest.raises(HeartbeatError) as exc3:
            await rt.heartbeat.resume_task(task.task_id, actor="user")
        assert exc3.value.code == "task_cancelled"
        with pytest.raises(HeartbeatError) as exc4:
            await rt.heartbeat.pause_task(task.task_id, actor="user")
        assert exc4.value.code == "task_cancelled"
        with pytest.raises(HeartbeatError) as exc5:
            await rt.heartbeat.run_now(task.task_id, actor="agent")
        assert exc5.value.code == "user_only"


# ---------------------------------------------------------------- T06-08


async def test_t06_08_restart_preserves_tasks_schedules_history_and_cancelled_never_revives(
    tmp_path: Path,
) -> None:
    """T06-08 服务重启保留任务/计划/历史；暂停保持暂停，取消任务绝不复活。"""
    clock1 = FrozenClock(START)
    settings1 = _settings(tmp_path)
    registry1 = LlmRegistry()
    llm1 = FakeLlm([text_stream("重启前检查")])
    registry1.register(llm1, name="fake", make_default=SELECTION)
    rt1 = await Runtime.create(settings1, llm=registry1, clock=clock1)
    try:
        active_task = await rt1.heartbeat.create_task(
            title="重启后继续A", objective="持续观察A", schedule_mode="fixed", interval_seconds=5.0
        )
        other_task = await rt1.heartbeat.create_task(
            title="重启后继续B",
            objective="持续观察B",
            schedule_mode="agent",
            interval_seconds=10.0,
        )
        paused_task = await rt1.heartbeat.create_task(
            title="保持暂停", objective="暂停", schedule_mode="fixed", interval_seconds=5.0
        )
        cancelled_task = await rt1.heartbeat.create_task(
            title="保持取消", objective="取消", schedule_mode="fixed", interval_seconds=5.0
        )
        await rt1.heartbeat.pause_task(paused_task.task_id, actor="user")
        await rt1.heartbeat.cancel_task(cancelled_task.task_id, actor="user")
        clock1.advance(5)
        await rt1.scheduler.tick()
        assert llm1.calls == 1
        active_before = rt1.heartbeat.describe_task(active_task.task_id)
        assert active_before is not None
        session_a = active_before["task"]["session_id"]
        assert session_a is not None
        assert len(active_before["history"]) == 1
    finally:
        await rt1.close()

    # 重启（新 Runtime 同 data_dir）：恢复不调用模型。
    restart_at = clock1.now()
    clock2 = FrozenClock(restart_at)
    registry2 = LlmRegistry()
    llm2 = FakeLlm([text_stream("重启后A继续"), text_stream("重启后B继续")])
    registry2.register(llm2, name="fake", make_default=SELECTION)
    rt2 = await Runtime.create(_settings(tmp_path), llm=registry2, clock=clock2)
    try:
        assert llm2.calls == 0, "重启恢复只对齐持久化状态，不调模型"
        detail_a = rt2.heartbeat.describe_task(active_task.task_id)
        assert detail_a is not None
        assert detail_a["status"] == "active"
        assert detail_a["history"] and len(detail_a["history"]) == 1
        assert detail_a["task"]["session_id"] == session_a
        assert detail_a["task"]["next_check_at"] == _iso(START + timedelta(seconds=10))
        assert detail_a["schedule"]["schedule_status"] == "active"
        assert (
            detail_a["schedule"]["schedule_next_fire_at"]
            == (START + timedelta(seconds=10)).isoformat()
        )

        detail_b = rt2.heartbeat.describe_task(other_task.task_id)
        assert detail_b is not None
        assert detail_b["status"] == "active"
        assert detail_b["task"]["next_check_at"] == _iso(START + timedelta(seconds=10))

        detail_paused = rt2.heartbeat.describe_task(paused_task.task_id)
        assert detail_paused is not None
        assert detail_paused["status"] == "paused"
        assert detail_paused["task"]["next_check_at"] is None
        assert detail_paused["history"] == []

        detail_cancelled = rt2.heartbeat.describe_task(cancelled_task.task_id)
        assert detail_cancelled is not None
        assert detail_cancelled["status"] == "cancelled"
        assert detail_cancelled["task"]["next_check_at"] is None
        assert detail_cancelled["history"] == []

        # 到点后：两个 active 任务各执行一次，A 复用重启前主会话；暂停/取消任务不执行。
        clock2.advance(5)
        await rt2.scheduler.tick()
        assert llm2.calls == 2
        after_a = rt2.heartbeat.describe_task(active_task.task_id)
        after_b = rt2.heartbeat.describe_task(other_task.task_id)
        assert after_a is not None and after_b is not None
        assert len(after_a["history"]) == 2
        assert after_a["task"]["session_id"] == session_a
        assert after_a["history"][0]["status"] == "completed"
        assert "session_created" not in after_a["history"][0]["policy_notes"]
        assert after_b["task"]["session_id"] is not None
        assert after_b["task"]["session_id"] != session_a
        assert len(after_b["history"]) == 1
        assert rt2.heartbeat.describe_task(paused_task.task_id)["history"] == []
        assert rt2.heartbeat.describe_task(cancelled_task.task_id)["history"] == []
        assert len(_session_dirs(_settings(tmp_path))) == 2
    finally:
        await rt2.close()


# ---------------------------------------------------------------- T06-10


async def test_t06_10_tasks_are_isolated_in_session_history_and_usage(tmp_path: Path) -> None:
    """T06-10 不同任务的主会话、历史、用量互相隔离，不注入彼此信息。"""
    clock = FrozenClock(START)
    usage = Usage(input_tokens=10, output_tokens=5)
    async with _runtime(tmp_path, clock=clock) as (rt, llm, settings):
        _set_script(
            llm,
            [text_stream("任务甲完成", usage=usage), text_stream("任务乙完成", usage=usage)],
        )
        alpha = await rt.heartbeat.create_task(
            title="任务甲",
            objective="ONLY_OBJ_ALPHA 观察甲目标",
            exploration_directions=["方向甲"],
            schedule_mode="fixed",
            interval_seconds=5.0,
        )
        beta = await rt.heartbeat.create_task(
            title="任务乙",
            objective="ONLY_OBJ_BETA 观察乙目标",
            exploration_directions=["方向乙"],
            schedule_mode="fixed",
            interval_seconds=5.0,
        )
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 2
        d_alpha = rt.heartbeat.describe_task(alpha.task_id)
        d_beta = rt.heartbeat.describe_task(beta.task_id)
        assert d_alpha is not None and d_beta is not None
        sid_alpha = d_alpha["task"]["session_id"]
        sid_beta = d_beta["task"]["session_id"]
        assert sid_alpha and sid_beta and sid_alpha != sid_beta
        assert len(_session_dirs(settings)) == 2
        assert len(d_alpha["history"]) == 1 and len(d_beta["history"]) == 1
        assert d_alpha["history"][0]["task_id"] == alpha.task_id
        assert d_beta["history"][0]["task_id"] == beta.task_id
        assert d_alpha["usage"]["tokens_today"] == 15
        assert d_beta["usage"]["tokens_today"] == 15
        assert d_alpha["usage"]["total_checks"] == 1
        assert d_beta["usage"]["total_checks"] == 1
        raw_alpha = _session_text(settings, sid_alpha)
        raw_beta = _session_text(settings, sid_beta)
        assert "ONLY_OBJ_ALPHA" in raw_alpha and "ONLY_OBJ_BETA" not in raw_alpha
        assert "ONLY_OBJ_BETA" in raw_beta and "ONLY_OBJ_ALPHA" not in raw_beta
        assert "方向甲" in raw_alpha and "方向乙" not in raw_alpha
        assert "方向乙" in raw_beta and "方向甲" not in raw_beta


# ---------------------------------------------------------------- T06-11


async def test_t06_11_unauthorized_direction_cannot_start_exploration(tmp_path: Path) -> None:
    """T06-11 未授权方向不能开始探索：越权方向被服务层拒绝，授权方向可正常提交。"""
    clock = FrozenClock(START)
    async with _runtime(tmp_path, clock=clock) as (rt, llm, settings):
        task = await rt.heartbeat.create_task(
            title="只允许检查日志",
            objective="观察日志异常",
            exploration_directions=["检查日志"],
            schedule_mode="fixed",
            interval_seconds=5.0,
        )
        with pytest.raises(HeartbeatError) as exc:
            rt.heartbeat.tool_submit_report_fields(outcome="continue", summary="不在检查回合")
        assert exc.value.code == "not_in_heartbeat_check"
        _set_script(
            llm,
            [
                tool_stream(
                    [
                        _report_call(
                            outcome="suggest",
                            summary="试图越权",
                            suggestion="安装新软件",
                            direction="安装软件",
                        )
                    ]
                ),
                tool_stream(
                    [
                        _report_call(
                            outcome="suggest",
                            summary="日志有异常",
                            suggestion="建议查看错误日志",
                            direction="检查日志",
                        )
                    ]
                ),
                text_stream("本轮结束"),
            ],
        )
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 3
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        record = detail["history"][0]
        assert record["status"] == "completed"
        assert record["outcome"] == "suggest"
        assert record["direction"] == "检查日志", "最终只接受授权方向"
        assert record["suggestion"] == "建议查看错误日志"
        assert record["notification"]["status"] == "emitted"
        raw = _session_text(settings, detail["task"]["session_id"])
        assert "direction_not_authorized" in raw, "越权方向必须被拒绝并反馈给模型"


# ---------------------------------------------------------------- T06-12


async def test_t06_12_model_cannot_expand_scope_budget_or_override_user_schedule(
    tmp_path: Path,
) -> None:
    """T06-12 模型不能借调度参数扩权/扩预算；用户手动设置优先；关闭自主调度后拒绝预约。"""
    # 工具参数封闭：额外字段（预算/目标等）直接校验拒绝。
    with pytest.raises(ValidationError):
        HeartbeatScheduleArgs.model_validate(
            {
                "task_id": "hb_12345678",
                "next_at": (START + timedelta(seconds=10)).isoformat(),
                "reason": "试探扩权",
                "budget": {"max_tokens_per_day": 999999},
            }
        )
    with pytest.raises(ValidationError):
        HeartbeatReportArgs.model_validate(
            {"outcome": "continue", "summary": "x", "objective": "扩大的目标"}
        )
    assert {tool.name for tool in build_heartbeat_tools()} == {
        "heartbeat_schedule",
        "heartbeat_report",
    }

    clock = FrozenClock(START)
    async with _runtime(tmp_path, clock=clock) as (rt, llm, settings):
        # 用户手动设定下一次时间 → owner=user，检查回合内 Agent 预约被拒。
        reserved = START + timedelta(seconds=20)
        locked = await rt.heartbeat.create_task(
            title="用户锁定调度",
            objective="观察",
            exploration_directions=["检查日志"],
            schedule_mode="agent",
            next_check_at=reserved,
        )
        assert locked.schedule_owner is ScheduleOwner.USER
        _set_script(
            llm,
            [
                tool_stream(
                    [
                        _report_call(),
                        _schedule_call(locked.task_id, START + timedelta(seconds=200), "试图改期"),
                    ]
                ),
                text_stream("完成"),
            ],
        )
        record = await rt.heartbeat.run_now(locked.task_id, actor="user")
        assert record.status.value == "completed"
        assert llm.calls == 2
        detail = rt.heartbeat.describe_task(locked.task_id)
        assert detail is not None
        assert detail["schedule"]["owner"] == "user"
        assert detail["task"]["next_check_at"] == _iso(reserved)
        raw_locked = _session_text(settings, detail["task"]["session_id"])
        assert "user_schedule_priority" in raw_locked

        # 关闭该任务 Agent 自主调度 → 检查内预约被拒，按默认间隔兜底。
        autonomous = await rt.heartbeat.create_task(
            title="关闭自主调度",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        await rt.heartbeat.update_task(
            autonomous.task_id, agent_schedule_allowed=False, actor="user"
        )
        _set_script(
            llm,
            [
                tool_stream(
                    [
                        _report_call(),
                        _schedule_call(
                            autonomous.task_id, START + timedelta(seconds=300), "试图预约"
                        ),
                    ]
                ),
                text_stream("完成"),
            ],
        )
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 4
        detail2 = rt.heartbeat.describe_task(autonomous.task_id)
        assert detail2 is not None
        assert detail2["schedule"]["agent_schedule_allowed"] is False
        assert detail2["schedule"]["owner"] == "system"
        assert detail2["task"]["next_check_at"] == _iso(START + timedelta(seconds=10))
        raw_auto = _session_text(settings, detail2["task"]["session_id"])
        assert "agent_scheduling_disabled" in raw_auto

        # 预算/授权/版本边界的直接校验。
        with pytest.raises(HeartbeatError) as exc_budget:
            await rt.heartbeat.create_task(
                title="超预算任务",
                objective="观察",
                budget=HeartbeatBudget(max_checks_per_day=11),
            )
        assert exc_budget.value.code == "budget_exceeds_global"
        now = clock.now()
        with pytest.raises(HeartbeatError) as exc_ver:
            await rt.heartbeat.agent_schedule_next(
                autonomous.task_id,
                next_at=now + timedelta(seconds=10),
                reason="旧版本",
                config_version=999,
            )
        assert exc_ver.value.code == "config_version_mismatch"
        with pytest.raises(HeartbeatError) as exc_reason:
            await rt.heartbeat.agent_schedule_next(
                autonomous.task_id, next_at=now + timedelta(seconds=10), reason="   "
            )
        assert exc_reason.value.code == "reason_required"
        with pytest.raises(HeartbeatError) as exc_far:
            await rt.heartbeat.agent_schedule_next(
                autonomous.task_id, next_at=now + timedelta(days=30), reason="太远"
            )
        assert exc_far.value.code == "next_check_too_far"
        with pytest.raises(HeartbeatError) as exc_soon:
            await rt.heartbeat.agent_schedule_next(
                autonomous.task_id, next_at=now + timedelta(seconds=1), reason="太近"
            )
        assert exc_soon.value.code == "next_check_too_soon"
        with pytest.raises(HeartbeatError) as exc_check:
            await rt.heartbeat.tool_schedule_next(
                task_id=autonomous.task_id, next_at=now + timedelta(seconds=10), reason="x"
            )
        assert exc_check.value.code == "not_in_heartbeat_check"


# ---------------------------------------------------------------- T06-13


async def test_t06_13_interaction_yield_policies(tmp_path: Path) -> None:
    """T06-13 用户实时交互时后台按策略让位：dynamic/yield 跳过，parallel 允许执行。"""
    clock = FrozenClock(START)
    async with _runtime(tmp_path, clock=clock) as (rt, llm, _settings_obj):
        rt.heartbeat.set_interaction_probe(lambda _sid: True)
        _set_script(llm, [text_stream("并行策略下继续执行")])
        dynamic_task = await rt.heartbeat.create_task(
            title="动态策略", objective="默认 dynamic", schedule_mode="fixed", interval_seconds=5.0
        )
        yield_task = await rt.heartbeat.create_task(
            title="让位策略",
            objective="显式 yield",
            schedule_mode="fixed",
            interval_seconds=5.0,
            resource_policy=ResourcePolicy.YIELD,
        )
        parallel_task = await rt.heartbeat.create_task(
            title="并行策略",
            objective="显式 parallel",
            schedule_mode="fixed",
            interval_seconds=5.0,
            resource_policy=ResourcePolicy.PARALLEL,
        )
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 1
        d_dynamic = rt.heartbeat.describe_task(dynamic_task.task_id)
        d_yield = rt.heartbeat.describe_task(yield_task.task_id)
        d_parallel = rt.heartbeat.describe_task(parallel_task.task_id)
        assert d_dynamic is not None and d_yield is not None and d_parallel is not None
        for detail in (d_dynamic, d_yield):
            record = detail["history"][0]
            assert record["status"] == "skipped"
            assert record["reason"] == "resource_yield"
            assert "resource_yield" in record["policy_notes"]
            assert detail["task"]["next_check_at"] == _iso(START + timedelta(seconds=10))
        assert d_dynamic["effective_policy"] == "dynamic"
        assert d_yield["effective_policy"] == "yield"
        assert d_parallel["history"][0]["status"] == "completed"
        assert d_parallel["history"][0]["outcome"] == "continue"


# ---------------------------------------------------------------- T06-14


async def test_t06_14_daily_check_and_token_budgets_cap_checks(tmp_path: Path) -> None:
    """T06-14 每日检查次数与 Token 预算上限：超限跳过不调模型，并排到预算恢复之后。"""
    dir_checks = tmp_path / "checks"
    dir_checks.mkdir()
    clock = FrozenClock(START)
    settings = _settings(
        dir_checks,
        heartbeat_max_checks_per_day=2,
        heartbeat_default_interval_s=5.0,
    )
    async with _runtime(dir_checks, clock=clock, settings=settings) as (rt, llm, _cfg):
        _set_script(llm, [text_stream("检查1"), text_stream("检查2"), text_stream("检查3")])
        task = await rt.heartbeat.create_task(
            title="检查次数上限", objective="观察", schedule_mode="fixed", interval_seconds=5.0
        )
        clock.advance(5)
        await rt.scheduler.tick()
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 2
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 2, "超过每日检查上限不得调用模型"
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        record = detail["history"][0]
        assert record["status"] == "skipped"
        assert record["reason"] == "budget_checks_per_day"
        assert detail["usage"]["checks_today"] == 2
        next_at = datetime.fromisoformat(detail["task"]["next_check_at"])
        assert next_at > clock.now()
        manual = await rt.heartbeat.run_now(task.task_id, actor="user")
        assert manual.status.value == "skipped"
        assert manual.reason == "budget_checks_per_day"
        assert llm.calls == 2

    dir_tokens = tmp_path / "tokens"
    dir_tokens.mkdir()
    clock2 = FrozenClock(START)
    settings2 = _settings(
        dir_tokens,
        heartbeat_max_tokens_per_day=50,
        heartbeat_max_tokens_per_check=1000,
        heartbeat_default_interval_s=5.0,
    )
    async with _runtime(dir_tokens, clock=clock2, settings=settings2) as (rt2, llm2, _cfg2):
        _set_script(
            llm2,
            [
                text_stream("消耗预算", usage=Usage(input_tokens=30, output_tokens=30)),
                text_stream("不应被调用"),
            ],
        )
        task2 = await rt2.heartbeat.create_task(
            title="Token 预算上限", objective="观察", schedule_mode="fixed", interval_seconds=5.0
        )
        clock2.advance(5)
        await rt2.scheduler.tick()
        assert llm2.calls == 1
        detail2 = rt2.heartbeat.describe_task(task2.task_id)
        assert detail2 is not None
        first = detail2["history"][0]
        assert first["status"] == "completed"
        assert first["tokens_input"] == 30 and first["tokens_output"] == 30
        assert detail2["usage"]["tokens_today"] == 60
        clock2.advance(5)
        await rt2.scheduler.tick()
        assert llm2.calls == 1
        detail3 = rt2.heartbeat.describe_task(task2.task_id)
        assert detail3 is not None
        skipped = detail3["history"][0]
        assert skipped["status"] == "skipped"
        assert skipped["reason"] == "budget_tokens_per_day"
        assert detail3["usage"]["tokens_today"] == 60
        assert datetime.fromisoformat(detail3["task"]["next_check_at"]) > clock2.now()


class _SlowRunner:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def run_check(self, request: HeartbeatCheckRequest) -> HeartbeatRunResult:
        self.started.set()
        await self.release.wait()
        return HeartbeatRunResult(
            status="completed", text="慢检查完成", tokens_input=1, tokens_output=1, steps=1
        )


class _HangingRunner:
    async def run_check(self, request: HeartbeatCheckRequest) -> HeartbeatRunResult:
        await asyncio.sleep(5)
        return HeartbeatRunResult(status="completed", text="never")


class _GarbageRunner:
    async def run_check(self, request: HeartbeatCheckRequest) -> Any:
        return object()


class _NoneRunner:
    async def run_check(self, request: HeartbeatCheckRequest) -> Any:
        return None


class _FailingRunner:
    async def run_check(self, request: HeartbeatCheckRequest) -> HeartbeatRunResult:
        raise RuntimeError("runner boom")


class _TimeoutResultRunner:
    async def run_check(self, request: HeartbeatCheckRequest) -> HeartbeatRunResult:
        return HeartbeatRunResult(status="timeout", detail="runner timeout")


async def test_t06_14_concurrency_limit_and_runner_faults_are_safe(tmp_path: Path) -> None:
    """T06-14 并发上限 + T06-15 超时/无效输出安全处理（受控假宿主，非真实模型）。"""
    clock = FrozenClock(START)
    settings = _settings(tmp_path, heartbeat_max_check_duration_s=0.05)
    async with _runtime(tmp_path, clock=clock, settings=settings) as (rt, llm, _cfg):
        task_a = await rt.heartbeat.create_task(
            title="并发任务A", objective="观察A", schedule_mode="fixed", interval_seconds=5.0
        )
        task_b = await rt.heartbeat.create_task(
            title="并发任务B", objective="观察B", schedule_mode="fixed", interval_seconds=5.0
        )
        slow = _SlowRunner()
        rt.heartbeat.set_runner(slow)
        running = asyncio.create_task(rt.heartbeat.run_now(task_a.task_id, actor="user"))
        await asyncio.wait_for(slow.started.wait(), timeout=1.0)
        skipped = await rt.heartbeat.run_now(task_b.task_id, actor="user")
        assert skipped.status.value == "skipped"
        assert skipped.reason == "concurrency_limit"
        assert llm.calls == 0
        slow.release.set()
        completed = await running
        assert completed.status.value == "completed"

        rt.heartbeat.set_runner(_HangingRunner())
        timed_out = await rt.heartbeat.run_now(task_a.task_id, actor="user")
        assert timed_out.status.value == "timeout"
        assert "timeout after" in timed_out.reason

        rt.heartbeat.set_runner(_GarbageRunner())
        garbage = await rt.heartbeat.run_now(task_a.task_id, actor="user")
        assert garbage.status.value == "failed"
        assert "invalid_runner_result" in garbage.reason

        rt.heartbeat.set_runner(_NoneRunner())
        empty = await rt.heartbeat.run_now(task_a.task_id, actor="user")
        assert empty.status.value == "failed"
        assert empty.reason == "runner returned no result"

        rt.heartbeat.set_runner(_FailingRunner())
        crashed = await rt.heartbeat.run_now(task_a.task_id, actor="user")
        assert crashed.status.value == "failed"
        assert "RuntimeError: runner boom" in crashed.reason

        rt.heartbeat.set_runner(_TimeoutResultRunner())
        timeout_result = await rt.heartbeat.run_now(task_a.task_id, actor="user")
        assert timeout_result.status.value == "timeout"
        assert timeout_result.reason == "runner timeout"
        assert llm.calls == 0
        assert rt.heartbeat.usage_for(task_a.task_id).checks_today == 6


# ---------------------------------------------------------------- T06-15


async def test_t06_15_malformed_model_outputs_do_not_break_check(tmp_path: Path) -> None:
    """T06-15 模型无效输出/非法预约时间：工具返回错误给模型，本轮安全收敛不崩溃。"""
    clock = FrozenClock(START)
    async with _runtime(tmp_path, clock=clock) as (rt, llm, settings):
        task = await rt.heartbeat.create_task(
            title="无效输出安全",
            objective="观察",
            exploration_directions=["检查日志"],
            schedule_mode="fixed",
            interval_seconds=5.0,
        )
        _set_script(
            llm,
            [
                tool_stream(
                    [
                        (
                            "call_bad_outcome",
                            "heartbeat_report",
                            {"outcome": "nonsense", "summary": "非法结论"},
                        )
                    ]
                ),
                tool_stream(
                    [
                        (
                            "call_bad_dir",
                            "heartbeat_report",
                            {
                                "outcome": "suggest",
                                "summary": "越权方向",
                                "direction": "安装软件",
                            },
                        )
                    ]
                ),
                tool_stream(
                    [
                        (
                            "call_bad_time",
                            "heartbeat_schedule",
                            {
                                "task_id": task.task_id,
                                "next_at": "not-a-time",
                                "reason": "非法时间",
                            },
                        )
                    ]
                ),
                text_stream("模型最终只给出文本结论"),
            ],
        )
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 4
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        record = detail["history"][0]
        assert record["status"] == "completed"
        assert record["outcome"] == "continue"
        assert record["summary"] == "模型最终只给出文本结论"
        assert record["direction"] is None
        assert "default_outcome_continue" in record["policy_notes"]
        assert detail["task"]["next_check_at"] == _iso(START + timedelta(seconds=10))
        raw = _session_text(settings, detail["task"]["session_id"])
        assert "invalid_outcome" in raw
        assert "direction_not_authorized" in raw
        assert "invalid_next_check_at" in raw


# ---------------------------------------------------------------- T06-16


async def test_t06_16_notification_intents_respect_dnd_cooldown_limits_and_modes(
    tmp_path: Path,
) -> None:
    """T06-16 通知意图：免打扰/冷却/每日上限/关闭/摘要模式不回退，高优先级 DND 例外。"""
    start = datetime(2026, 12, 17, 7, 0, tzinfo=UTC)
    clock = FrozenClock(start)
    settings = _settings(
        tmp_path,
        heartbeat_notification_daily_limit=2,
        heartbeat_notification_cooldown_s=60.0,
        heartbeat_dnd_start="08:00",
        heartbeat_dnd_end="09:00",
        heartbeat_timezone="UTC",
    )
    async with _runtime(tmp_path, clock=clock, settings=settings) as (rt, llm, _cfg):
        notices: list[Any] = []

        async def on_notice(payload: Any) -> None:
            notices.append(payload)

        rt.notice_bus.on(EVENT_NOTICE, on_notice)
        script: list[Any] = []
        for index in range(1, 9):
            script.extend(_suggest_script(f"建议{index}"))
        _set_script(llm, script)

        task = await rt.heartbeat.create_task(
            title="通知策略", objective="观察", schedule_mode="fixed", interval_seconds=5.0
        )
        rec1 = await rt.heartbeat.run_now(task.task_id, actor="user")
        assert rec1.notification is not None
        assert rec1.notification["status"] == "emitted"
        assert rec1.notification["reason"] == "ok"
        assert rec1.notification["text"] == "建议1"

        clock.advance(10)
        rec2 = await rt.heartbeat.run_now(task.task_id, actor="user")
        assert rec2.notification is not None
        assert rec2.notification["status"] == "suppressed"
        assert rec2.notification["reason"] == "cooldown"

        clock.advance(51)  # 07:01:01，距上次发送 61s，冷却已过
        rec3 = await rt.heartbeat.run_now(task.task_id, actor="user")
        assert rec3.notification is not None
        assert rec3.notification["status"] == "emitted"
        assert rec3.notification["text"] == "建议3"

        clock.advance(61)  # 07:02:02，冷却已过但当日已达上限 2
        rec4 = await rt.heartbeat.run_now(task.task_id, actor="user")
        assert rec4.notification is not None
        assert rec4.notification["status"] == "suppressed"
        assert rec4.notification["reason"] == "daily_limit"

        # 进入免打扰时段 08:30（UTC）：普通优先级被抑制。
        clock.advance(5278)
        rec5 = await rt.heartbeat.run_now(task.task_id, actor="user")
        assert rec5.notification is not None
        assert rec5.notification["status"] == "suppressed"
        assert rec5.notification["reason"] == "dnd"

        # 高优先级任务在 DND 中仍可放行（紧急例外）。
        high = await rt.heartbeat.create_task(
            title="紧急通知",
            objective="观察",
            priority="high",
            schedule_mode="fixed",
            interval_seconds=5.0,
        )
        rec6 = await rt.heartbeat.run_now(high.task_id, actor="user")
        assert rec6.notification is not None
        assert rec6.notification["status"] == "emitted"
        assert rec6.notification["dnd_bypassed"] == "high_priority"
        assert rec6.notification["text"] == "建议6"

        off = await rt.heartbeat.create_task(
            title="关闭通知",
            objective="观察",
            notification={"mode": "off"},
            schedule_mode="fixed",
            interval_seconds=5.0,
        )
        rec7 = await rt.heartbeat.run_now(off.task_id, actor="user")
        assert rec7.notification is not None
        assert rec7.notification["status"] == "suppressed"
        assert rec7.notification["reason"] == "notification_off"

        digest = await rt.heartbeat.create_task(
            title="摘要模式",
            objective="观察",
            notification={"mode": "digest"},
            schedule_mode="fixed",
            interval_seconds=5.0,
        )
        rec8 = await rt.heartbeat.run_now(digest.task_id, actor="user")
        assert rec8.notification is not None
        assert rec8.notification["status"] == "deferred"
        assert rec8.notification["reason"] == "digest_mode"

        assert len(notices) == 3, "只有实际放行的通知才广播 notice"
        assert [payload.text for payload in notices] == ["建议1", "建议3", "建议6"]
        assert all(payload.source == "heartbeat" for payload in notices)
