"""TASK-06 CHECK-02：用户中途接管与并发安全（确定性同步点，不依赖 sleep 碰运气）。

**测试边界**：受控时钟 `FrozenClock` + 门控 `_GatedFakeLlm`（在指定模型调用处用
`asyncio.Event` 阻塞，模拟"模型检查已开始未返回"），真实走过 Agent 循环与工具执行器；
用户操作走真实服务方法（`update_task/pause_task/cancel_task`），不是模拟状态。

覆盖（模型已开始未返回时用户抢先接管）：
1. 检查过程中暂停；
2. 检查过程中取消；
3. 检查过程中修改下一次预约（分别覆盖"用户先改、模型旧预约被拒"与"模型先预约、
   用户后改、旧预约失效且旧结果不覆盖"）；
4. 检查过程中关闭自主调度（覆盖模型已落下 Agent 预约后被撤销）；
5. 检查过程中撤销授权 / 收窄允许探索方向（旧结论不写回、不发通知、工具调用被拒）；
6. 定时触发与事件触发同时到达同一任务（不重复检查、锁与并发计数正确释放）；
7. 检查耗时超过最小间隔时，排队/重叠触发仍被跳过（按 finished_at 计算间隔）。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.intelligence.contracts.types import LlmRequest, StreamChunk
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.types.cancel import CancelToken
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.runtime.heartbeat.service import HeartbeatError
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


class _GatedFakeLlm(FakeLlm):
    """在指定模型调用序号处阻塞的受控模型：用于制造"检查已开始、模型尚未返回"的同步点。"""

    def __init__(self, script: list[Any], *, gates: set[int] | None = None) -> None:
        super().__init__(script)
        self._gate_indices = set(gates or set())
        self.started: dict[int, asyncio.Event] = {
            index: asyncio.Event() for index in self._gate_indices
        }
        self.release: dict[int, asyncio.Event] = {
            index: asyncio.Event() for index in self._gate_indices
        }

    def stream(
        self, request: LlmRequest, *, cancel: CancelToken | None = None
    ) -> AsyncIterator[StreamChunk]:
        index = len(self.requests)
        inner = super().stream(request, cancel=cancel)
        if index not in self._gate_indices:
            return inner

        async def gated() -> AsyncIterator[StreamChunk]:
            self.started[index].set()
            await self.release[index].wait()
            async for chunk in inner:
                yield chunk

        return gated()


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
        "proactive_enabled": False,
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
async def _runtime(
    tmp_path: Path,
    *,
    clock: FrozenClock,
    llm: FakeLlm,
    settings: Settings | None = None,
):
    config = settings or _settings(tmp_path)
    registry = LlmRegistry()
    registry.register(llm, name="fake", make_default=SELECTION)
    rt = await Runtime.create(config, llm=registry, clock=clock)
    try:
        yield rt, config
    finally:
        await rt.close()


def _report_call(
    call_id: str = "call_report",
    *,
    outcome: str = "suggest",
    summary: str = "模型结论",
    suggestion: str | None = "旧建议",
    direction: str | None = None,
) -> tuple[str, str, dict[str, Any]]:
    args: dict[str, Any] = {"outcome": outcome, "summary": summary}
    if suggestion is not None:
        args["suggestion"] = suggestion
    if direction is not None:
        args["direction"] = direction
    return (call_id, "heartbeat_report", args)


def _schedule_call(
    task_id: str, next_at: datetime, reason: str, *, call_id: str = "call_sched"
) -> tuple[str, str, dict[str, Any]]:
    return (
        call_id,
        "heartbeat_schedule",
        {"task_id": task_id, "next_at": next_at.isoformat(), "reason": reason},
    )


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _session_text(settings: Settings, session_id: str) -> str:
    path = settings.session_dir / session_id / "session.jsonl"
    return path.read_text(encoding="utf-8")


async def _start_due_check(
    rt: Runtime, llm: _GatedFakeLlm, clock: FrozenClock, *, advance_s: float, gate: int = 0
) -> asyncio.Task[Any]:
    """把时钟推进到任务到期并开始调度 tick；停在指定模型调用的门控同步点。"""
    clock.advance(advance_s)
    tick_task = asyncio.create_task(rt.scheduler.tick())
    await asyncio.wait_for(llm.started[gate].wait(), timeout=2.0)
    return tick_task


async def _finish_gated(tick_task: asyncio.Task[Any], llm: _GatedFakeLlm, gate: int = 0) -> None:
    llm.release[gate].set()
    await asyncio.wait_for(tick_task, timeout=3.0)


async def _event(rt: Runtime, *, event_id: str, at: datetime, task_id: str) -> TriggerRecord:
    rule_id = f"rule_{task_id}"
    if rt.events.get_rule(rule_id) is None:
        rt.events.add_rule(
            TriggerRule(
                id=rule_id,
                event_types=("device.offline",),
                intent="heartbeat_check",
                intent_payload={"heartbeat_task_id": task_id},
                created_at=START,
                updated_at=START,
            )
        )
    await rt.events.publish(
        ExternalEvent(
            event_id=event_id,
            event_type="device.offline",
            source="test.sensor",
            subject="sensor.demo",
            occurred_at=at,
            received_at=at,
            scope="local",
            payload={"available": False},
        )
    )
    assert await rt.events.tick() == 1
    rows = rt.scheduler.list_triggers(origin=TriggerOrigin.EVENT)
    record = [row for row in rows if row.event_id == event_id]
    assert len(record) == 1
    return record[0]


# ---------------------------------------------------------------- 1. 检查过程中暂停


async def test_check02_pause_during_check_does_not_reactivate_or_apply_stale_result(
    tmp_path: Path,
) -> None:
    clock = FrozenClock(START)
    agent_reserve = START + timedelta(seconds=200)
    llm = _GatedFakeLlm(
        [
            tool_stream(
                [
                    _report_call(summary="暂停前旧结论", suggestion="旧建议", direction="检查日志"),
                    _schedule_call("PLACEHOLDER", agent_reserve, "试图在暂停后继续"),
                ]
            ),
            text_stream("本轮结束"),
        ],
        gates={0},
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, settings):
        task = await rt.heartbeat.create_task(
            title="暂停接管",
            objective="观察",
            exploration_directions=["检查日志"],
            schedule_mode="fixed",
            interval_seconds=5.0,
        )
        # 把任务 id 注入脚本中的预约调用参数（受控脚本）。重建脚本更直接：
        llm._script[:] = [
            tool_stream(
                [
                    _report_call(summary="暂停前旧结论", suggestion="旧建议", direction="检查日志"),
                    _schedule_call(task.task_id, agent_reserve, "试图在暂停后继续"),
                ]
            ),
            text_stream("本轮结束"),
        ]
        tick_task = await _start_due_check(rt, llm, clock, advance_s=5)

        # 检查进行中：RUNNING 记录存在；普通读取状态（describe_task → store.load）不得
        # 把并发中仍在 RUNNING 的检查误标为 INTERRUPTED。
        detail_running = rt.heartbeat.describe_task(task.task_id)
        assert detail_running is not None
        assert detail_running["history"][0]["status"] == "running"
        assert rt.heartbeat.inflight != frozenset()

        paused = await rt.heartbeat.pause_task(task.task_id, actor="user", reason="用户暂停")
        assert paused.status.value == "paused"
        assert paused.next_check_at is None
        assert paused.config_version == 2

        await _finish_gated(tick_task, llm)

        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["status"] == "paused", "旧模型结果不得把暂停任务重新激活"
        assert detail["task"]["next_check_at"] is None
        assert detail["schedule"]["schedule_next_fire_at"] is None
        assert detail["schedule"]["schedule_status"] != "active"
        assert detail["config_version"] == 2
        assert detail["task"]["last_outcome"] is None, "过期模型结论不得覆盖任务投影"
        record = detail["history"][0]
        assert record["status"] == "completed"
        assert record["outcome"] is None
        assert "stale_result_ignored" in record["policy_notes"]
        assert llm.calls == 2
        session_id = detail["task"]["session_id"]
        assert session_id is not None
        raw = _session_text(settings, session_id)
        assert "config_version_mismatch" in raw, "用户接管后旧模型工具调用必须被拒绝"

        # 暂停期间不再有检查；锁与并发计数已释放。
        clock.advance(360)
        await rt.scheduler.tick()
        assert llm.calls == 2
        assert rt.heartbeat.inflight == frozenset()
        assert not rt.heartbeat._check_lock(task.task_id).locked()
        with pytest.raises(HeartbeatError) as exc:
            await rt.heartbeat.run_now(task.task_id, actor="user")
        assert exc.value.code == "task_not_active"


# ---------------------------------------------------------------- 2. 检查过程中取消


async def test_check02_cancel_during_check_never_resurrects(tmp_path: Path) -> None:
    clock = FrozenClock(START)
    llm = _GatedFakeLlm(
        [tool_stream([_report_call(summary="取消前旧结论")]), text_stream("本轮结束")],
        gates={0},
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, _settings):
        task = await rt.heartbeat.create_task(
            title="取消接管",
            objective="观察",
            exploration_directions=["检查日志"],
            schedule_mode="fixed",
            interval_seconds=5.0,
        )
        tick_task = await _start_due_check(rt, llm, clock, advance_s=5)

        cancelled = await rt.heartbeat.cancel_task(task.task_id, actor="user", reason="用户取消")
        assert cancelled.status.value == "cancelled"
        assert cancelled.next_check_at is None
        assert cancelled.schedule_id is None
        assert cancelled.config_version == 2

        await _finish_gated(tick_task, llm)

        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["status"] == "cancelled"
        assert detail["task"]["next_check_at"] is None
        assert detail["schedule"]["schedule_status"] is None
        assert detail["config_version"] == 2
        assert detail["task"]["last_outcome"] is None
        record = detail["history"][0]
        assert record["status"] == "completed"
        assert record["outcome"] is None
        assert "stale_result_ignored" in record["policy_notes"]

        clock.advance(360)
        await rt.scheduler.tick()
        assert llm.calls == 2
        assert rt.heartbeat.inflight == frozenset()
        with pytest.raises(HeartbeatError) as exc:
            await rt.heartbeat.resume_task(task.task_id, actor="user")
        assert exc.value.code == "task_cancelled"
        assert rt.heartbeat.describe_task(task.task_id)["status"] == "cancelled"  # type: ignore[index]


# ---------------------------------------------------------------- 3. 检查过程中修改预约


async def test_check02_user_changes_next_check_while_model_has_not_acted_yet(
    tmp_path: Path,
) -> None:
    """用户先改预约：模型随后提交的旧预约/旧报告被拒绝，用户新时间生效。"""
    clock = FrozenClock(START)
    agent_reserve = START + timedelta(seconds=60)
    user_time = START + timedelta(seconds=70)
    llm = _GatedFakeLlm(
        [
            tool_stream(
                [
                    _report_call(summary="修改前旧结论", direction="检查日志"),
                    _schedule_call("PLACEHOLDER", agent_reserve, "旧预约"),
                ]
            ),
            text_stream("本轮结束"),
            text_stream("用户新时间到点检查"),
        ],
        gates={0},
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, settings):
        task = await rt.heartbeat.create_task(
            title="修改预约接管",
            objective="观察",
            exploration_directions=["检查日志"],
            schedule_mode="agent",
            interval_seconds=10.0,
        )
        llm._script[0] = tool_stream(
            [
                _report_call(summary="修改前旧结论", direction="检查日志"),
                _schedule_call(task.task_id, agent_reserve, "旧预约"),
            ]
        )
        tick_task = await _start_due_check(rt, llm, clock, advance_s=10)

        updated = await rt.heartbeat.update_task(
            task.task_id, next_check_at=user_time, reason="用户改成 70 秒后"
        )
        assert updated.schedule_owner.value == "user"
        assert updated.next_check_at == user_time
        assert updated.config_version == 2

        await _finish_gated(tick_task, llm)

        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["task"]["next_check_at"] == _iso(user_time)
        assert detail["schedule"]["owner"] == "user"
        assert detail["schedule"]["schedule_next_fire_at"] == user_time.isoformat()
        assert detail["config_version"] == 2
        assert detail["task"]["last_outcome"] is None
        assert "stale_result_ignored" in detail["history"][0]["policy_notes"]
        assert "config_version_mismatch" in _session_text(settings, detail["task"]["session_id"])
        calls_after_first = llm.calls

        # 旧模型预约时间（START+60）不再触发；用户新时间（START+70）才执行。
        clock.advance(50)  # now START+60
        await rt.scheduler.tick()
        assert llm.calls == calls_after_first
        assert len(rt.heartbeat.describe_task(task.task_id)["history"]) == 1  # type: ignore[index]

        clock.advance(10)  # now START+70
        await rt.scheduler.tick()
        assert llm.calls == calls_after_first + 1
        detail2 = rt.heartbeat.describe_task(task.task_id)
        assert detail2 is not None
        assert len(detail2["history"]) == 2
        assert detail2["history"][0]["trigger_origin"] == "schedule"
        assert detail2["history"][0]["config_version"] == 2


async def test_check02_agent_reservation_landed_then_user_overrides_mid_check(
    tmp_path: Path,
) -> None:
    """模型先预约成功，随即用户中途改期：旧预约失效，旧模型结果不得覆盖用户设置。"""
    clock = FrozenClock(START)
    agent_reserve = START + timedelta(seconds=60)
    user_time = START + timedelta(seconds=70)
    llm = _GatedFakeLlm(
        [
            tool_stream([_schedule_call("PLACEHOLDER", agent_reserve, "Agent 先预约")]),
            tool_stream(
                [_report_call(summary="覆盖前旧结论", suggestion="旧建议", direction="检查日志")]
            ),
            text_stream("完成"),
            text_stream("用户新时间检查"),
        ],
        gates={1},
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, settings):
        task = await rt.heartbeat.create_task(
            title="先预约后改期",
            objective="观察",
            exploration_directions=["检查日志"],
            schedule_mode="agent",
            interval_seconds=10.0,
        )
        llm._script[0] = tool_stream([_schedule_call(task.task_id, agent_reserve, "Agent 先预约")])
        tick_task = await _start_due_check(rt, llm, clock, advance_s=10, gate=1)

        mid = rt.heartbeat.describe_task(task.task_id)
        assert mid is not None
        assert mid["schedule"]["owner"] == "agent"
        assert mid["task"]["next_check_at"] == _iso(agent_reserve)
        assert mid["schedule"]["schedule_next_fire_at"] == agent_reserve.isoformat()

        updated = await rt.heartbeat.update_task(
            task.task_id, next_check_at=user_time, reason="用户后改期"
        )
        assert updated.schedule_owner.value == "user"
        assert updated.next_check_at == user_time
        assert updated.config_version == 2

        await _finish_gated(tick_task, llm, gate=1)

        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["task"]["next_check_at"] == _iso(user_time), "旧 Agent 预约不得覆盖用户设置"
        assert detail["schedule"]["owner"] == "user"
        assert detail["schedule"]["schedule_next_fire_at"] == user_time.isoformat()
        assert detail["config_version"] == 2
        assert detail["task"]["last_outcome"] is None
        record = detail["history"][0]
        assert record["outcome"] is None
        assert "stale_result_ignored" in record["policy_notes"]
        assert "config_version_mismatch" in _session_text(settings, detail["task"]["session_id"])
        calls_after_first = llm.calls

        clock.advance(50)  # now START+60 = 旧 Agent 预约时间
        await rt.scheduler.tick()
        assert llm.calls == calls_after_first, "旧预约时间点不得触发检查"
        clock.advance(10)  # now START+70 = 用户时间
        await rt.scheduler.tick()
        assert llm.calls == calls_after_first + 1
        detail2 = rt.heartbeat.describe_task(task.task_id)
        assert detail2 is not None
        assert len(detail2["history"]) == 2
        assert detail2["history"][0]["status"] == "completed"
        assert detail2["history"][0]["config_version"] == 2


# ---------------------------------------------------------------- 4. 关闭自主调度


async def test_check02_disable_autonomy_during_check_revokes_agent_reservation(
    tmp_path: Path,
) -> None:
    """模型先落下 Agent 预约，用户中途关闭自主调度：旧预约被撤销，系统按默认间隔排程。"""
    clock = FrozenClock(START)
    agent_reserve = START + timedelta(seconds=130)
    system_time = START + timedelta(seconds=20)
    llm = _GatedFakeLlm(
        [
            tool_stream([_schedule_call("PLACEHOLDER", agent_reserve, "Agent 预约")]),
            tool_stream(
                [
                    _report_call(
                        summary="关闭自主前旧结论", suggestion="旧建议", direction="检查日志"
                    )
                ]
            ),
            text_stream("完成"),
            text_stream("系统默认间隔检查"),
        ],
        gates={1},
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, settings):
        task = await rt.heartbeat.create_task(
            title="关闭自主调度",
            objective="观察",
            exploration_directions=["检查日志"],
            schedule_mode="agent",
            interval_seconds=10.0,
        )
        llm._script[0] = tool_stream([_schedule_call(task.task_id, agent_reserve, "Agent 预约")])
        tick_task = await _start_due_check(rt, llm, clock, advance_s=10, gate=1)

        mid = rt.heartbeat.describe_task(task.task_id)
        assert mid is not None
        assert mid["schedule"]["owner"] == "agent"
        assert mid["task"]["next_check_at"] == _iso(agent_reserve)

        updated = await rt.heartbeat.update_task(
            task.task_id, agent_schedule_allowed=False, reason="关闭自主调度"
        )
        assert updated.agent_schedule_allowed is False
        assert updated.schedule_owner.value == "system"
        assert updated.next_check_at == system_time, "关闭自主调度必须撤销已落地的 Agent 预约"
        assert updated.config_version == 2

        await _finish_gated(tick_task, llm, gate=1)

        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["schedule"]["agent_schedule_allowed"] is False
        assert detail["schedule"]["owner"] == "system"
        assert detail["task"]["next_check_at"] == _iso(system_time)
        assert detail["schedule"]["schedule_next_fire_at"] == system_time.isoformat()
        assert detail["config_version"] == 2
        assert detail["task"]["last_outcome"] is None
        record = detail["history"][0]
        assert record["outcome"] is None
        assert "stale_result_ignored" in record["policy_notes"]
        assert "config_version_mismatch" in _session_text(settings, detail["task"]["session_id"])
        calls_after_first = llm.calls

        # 在系统时间之前不触发；到系统默认时间才执行（不是 Agent 旧预约时间）。
        clock.advance(9)  # now START+19
        await rt.scheduler.tick()
        assert llm.calls == calls_after_first
        clock.advance(1)  # now START+20
        await rt.scheduler.tick()
        assert llm.calls == calls_after_first + 1
        detail2 = rt.heartbeat.describe_task(task.task_id)
        assert detail2 is not None
        assert len(detail2["history"]) == 2
        assert detail2["history"][0]["trigger_origin"] == "schedule"
        schedule_triggers = [
            t
            for t in rt.scheduler.list_triggers()
            if t.origin is TriggerOrigin.SCHEDULE
            and t.payload.get("heartbeat_task_id") == task.task_id
            and t.scheduled_for == system_time
        ]
        assert len(schedule_triggers) == 1
        assert schedule_triggers[0].status is TriggerStatus.PROCESSED


async def test_check02_disable_autonomy_before_reservation_rejects_stale_schedule(
    tmp_path: Path,
) -> None:
    """检查中途先关闭自主调度：模型随后提交的自主预约与旧结论均被拒绝，不新增 Agent 预约。"""
    clock = FrozenClock(START)
    agent_reserve = START + timedelta(seconds=130)
    system_time = START + timedelta(seconds=20)
    llm = _GatedFakeLlm(
        [
            tool_stream([_schedule_call("PLACEHOLDER", agent_reserve, "试图关闭后预约")]),
            tool_stream(
                [_report_call(summary="关闭前旧结论", suggestion="旧建议", direction="检查日志")]
            ),
            text_stream("本轮结束"),
            text_stream("系统默认间隔检查"),
        ],
        gates={0},
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, settings):
        task = await rt.heartbeat.create_task(
            title="先关闭自主再预约",
            objective="观察",
            exploration_directions=["检查日志"],
            schedule_mode="agent",
            interval_seconds=10.0,
        )
        llm._script[0] = tool_stream(
            [_schedule_call(task.task_id, agent_reserve, "试图关闭后预约")]
        )
        tick_task = await _start_due_check(rt, llm, clock, advance_s=10, gate=0)

        updated = await rt.heartbeat.update_task(
            task.task_id, agent_schedule_allowed=False, reason="关闭自主调度"
        )
        assert updated.agent_schedule_allowed is False
        # 此时模型尚未落下 Agent 预约（首轮模型调用还停在门控点），调度归属本就是 system，
        # 无需撤销；关闭自主调度只需拒绝随后到达的模型预约请求。
        assert updated.schedule_owner.value == "system"
        assert updated.config_version == 2

        await _finish_gated(tick_task, llm, gate=0)

        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["schedule"]["agent_schedule_allowed"] is False
        assert detail["schedule"]["owner"] == "system"
        assert detail["task"]["next_check_at"] == _iso(system_time)
        assert detail["schedule"]["schedule_next_fire_at"] == system_time.isoformat()
        assert detail["config_version"] == 2
        assert detail["task"]["last_outcome"] is None
        record = detail["history"][0]
        assert record["outcome"] is None
        assert "stale_result_ignored" in record["policy_notes"]
        assert "config_version_mismatch" in _session_text(settings, detail["task"]["session_id"])
        assert not any(
            change["field"] == "next_check_at" and change["source"] == "agent"
            for change in detail["changes"]
        ), "关闭自主调度后旧模型结果不得新增 Agent 预约"
        calls_after_first = llm.calls

        clock.advance(9)  # now START+19
        await rt.scheduler.tick()
        assert llm.calls == calls_after_first
        clock.advance(1)  # now START+20 = 系统默认间隔时间
        await rt.scheduler.tick()
        assert llm.calls == calls_after_first + 1
        detail2 = rt.heartbeat.describe_task(task.task_id)
        assert detail2 is not None
        assert len(detail2["history"]) == 2
        assert detail2["history"][0]["trigger_origin"] == "schedule"


# ---------------------------------------------------------------- 5. 撤权 / 收窄方向


async def test_check02_revoke_authorization_during_check_blocks_stale_result_and_resumes(
    tmp_path: Path,
) -> None:
    """检查中途撤销授权：旧工具调用被拒、旧结论不落地；重新授权后自动恢复检查。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm(
        [
            tool_stream(
                [
                    _report_call(
                        summary="撤权前旧结论",
                        suggestion="旧建议",
                        direction="检查日志",
                    )
                ]
            ),
            text_stream("本轮结束"),
            text_stream("重新授权后的检查"),
        ],
        gates={0},
    )
    settings = _settings(tmp_path, proactive_authorized_refs=("auth:heartbeat",))
    async with _runtime(tmp_path, clock=clock, llm=llm, settings=settings) as (rt, cfg):
        assert rt.proactive is None
        task = await rt.heartbeat.create_task(
            title="撤权接管",
            objective="观察",
            exploration_directions=["检查日志"],
            authorization_ref="auth:heartbeat",
            schedule_mode="fixed",
            interval_seconds=10.0,
        )
        tick_task = await _start_due_check(rt, llm, clock, advance_s=10)

        revoked = await rt.heartbeat.update_task(
            task.task_id, authorization_ref="auth:revoked", reason="用户撤销授权"
        )
        assert revoked.authorization_ref == "auth:revoked"
        assert revoked.config_version == 2

        await _finish_gated(tick_task, llm)

        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["authorization"]["authorization_ref"] == "auth:revoked"
        assert detail["config_version"] == 2
        assert detail["task"]["last_outcome"] is None
        record = detail["history"][0]
        assert record["outcome"] is None
        assert "stale_result_ignored" in record["policy_notes"]
        assert "config_version_mismatch" in _session_text(cfg, detail["task"]["session_id"])
        calls_after_first = llm.calls
        next_after_first = datetime.fromisoformat(detail["task"]["next_check_at"])
        assert next_after_first > clock.now()

        # 到点零模型跳过，且必须补排下一次（任务不因授权失效停摆）。
        clock.advance((next_after_first - clock.now()).total_seconds())
        await rt.scheduler.tick()
        assert llm.calls == calls_after_first, "撤权后不得再唤醒模型"
        detail_skipped = rt.heartbeat.describe_task(task.task_id)
        assert detail_skipped is not None
        skipped = detail_skipped["history"][0]
        assert skipped["status"] == "skipped"
        assert skipped["reason"] == "authorization_invalid"
        next_after_skip = datetime.fromisoformat(detail_skipped["task"]["next_check_at"])
        assert next_after_skip > clock.now(), "授权失效跳过也必须继续补排下次检查"

        # 用户重新授权（不改调度）：下一次到点自动恢复检查。
        restored = await rt.heartbeat.update_task(
            task.task_id, authorization_ref="auth:heartbeat", reason="用户重新授权"
        )
        assert restored.config_version == 3
        clock.advance((next_after_skip - clock.now()).total_seconds())
        await rt.scheduler.tick()
        assert llm.calls == calls_after_first + 1
        detail_final = rt.heartbeat.describe_task(task.task_id)
        assert detail_final is not None
        assert len(detail_final["history"]) == 3
        assert detail_final["history"][0]["status"] == "completed"
        assert detail_final["history"][0]["config_version"] == 3
        assert detail_final["status"] == "active"


async def test_check02_narrow_directions_during_check_discards_stale_report(
    tmp_path: Path,
) -> None:
    """检查中途收窄探索方向：已提交的旧方向结论不得写回任务投影或触发通知。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm(
        [
            tool_stream(
                [
                    _report_call(
                        summary="按旧方向给出的建议",
                        suggestion="安装新软件",
                        direction="安装软件",
                    )
                ]
            ),
            text_stream("完成"),
        ],
        gates={1},
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, _cfg):
        notices: list[Any] = []

        async def on_notice(payload: Any) -> None:
            notices.append(payload)

        rt.notice_bus.on(EVENT_NOTICE, on_notice)
        task = await rt.heartbeat.create_task(
            title="收窄方向接管",
            objective="观察",
            exploration_directions=["检查日志", "安装软件"],
            schedule_mode="fixed",
            interval_seconds=10.0,
        )
        tick_task = await _start_due_check(rt, llm, clock, advance_s=10, gate=1)

        narrowed = await rt.heartbeat.update_task(
            task.task_id,
            exploration_directions=["检查日志"],
            reason="用户收窄方向",
        )
        assert narrowed.exploration_directions == ("检查日志",)
        assert narrowed.config_version == 2

        await _finish_gated(tick_task, llm, gate=1)

        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert detail["authorization"]["exploration_directions"] == ["检查日志"]
        assert detail["config_version"] == 2
        assert detail["task"]["last_outcome"] is None
        record = detail["history"][0]
        assert record["status"] == "completed"
        assert record["outcome"] is None
        assert record["direction"] is None
        assert record["suggestion"] is None
        assert "stale_result_ignored" in record["policy_notes"]
        assert record["notification"] is None
        assert notices == [], "过期结论不得触发通知"
        assert llm.calls == 2


# ---------------------------------------------------------------- 6. 重叠触发 / 并发


async def test_check02_overlapping_schedule_and_event_triggers_run_once(tmp_path: Path) -> None:
    """定时与事件同时到达同一任务：只执行一次检查，锁与并发计数正确释放。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm(
        [
            tool_stream([_report_call(summary="重叠触发唯一检查")]),
            text_stream("完成"),
            text_stream("并发后继续"),
        ],
        gates={0},
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, _settings):
        task = await rt.heartbeat.create_task(
            title="重叠触发",
            objective="观察",
            exploration_directions=["检查日志"],
            schedule_mode="combined",
            interval_seconds=5.0,
        )
        clock.advance(5)
        detail_before = rt.heartbeat.describe_task(task.task_id)
        assert detail_before is not None
        schedule = detail_before["schedule"]
        schedule_trigger = TriggerRecord(
            id="trg_overlap_schedule",
            dedupe_key="dedupe_overlap_schedule",
            origin=TriggerOrigin.SCHEDULE,
            schedule_id=schedule["schedule_id"],
            schedule_version=schedule["schedule_version"],
            schedule_kind=ScheduleKind.HEARTBEAT,
            trigger_reason=TriggerReason.SCHEDULED,
            scheduled_for=clock.now(),
            fired_at=clock.now(),
            scope="local",
            payload={
                "heartbeat_task_id": task.task_id,
                "task_id": task.task_id,
                "config_version": task.config_version,
                "reason": "task_created",
            },
        )
        event_trigger = await _event(
            rt, event_id="evt_overlap", at=clock.now(), task_id=task.task_id
        )

        first = asyncio.create_task(rt.heartbeat.consume(schedule_trigger))
        second = asyncio.create_task(rt.heartbeat.consume(event_trigger))
        await asyncio.wait_for(llm.started[0].wait(), timeout=2.0)
        for _ in range(5):
            await asyncio.sleep(0)
        assert not second.done(), "第二个重叠触发仍在等待同一任务检查锁"

        llm.release[0].set()
        outcomes = await asyncio.wait_for(asyncio.gather(first, second), timeout=3.0)
        statuses = sorted(outcome[0].value for outcome in outcomes)
        assert statuses == ["processed", "skipped"], outcomes
        details = [outcome[1] for outcome in outcomes]
        assert any(detail.startswith("check:completed:") for detail in details)
        assert "min_interval_active" in details
        assert llm.calls == 2, "同一任务重叠触发不得重复调用模型（工具轮 + 收尾）"

        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert len(detail["history"]) == 1
        assert detail["usage"]["total_checks"] == 1
        assert rt.heartbeat.inflight == frozenset()
        assert not rt.heartbeat._check_lock(task.task_id).locked()
        assert not rt.heartbeat._task_lock(task.task_id).locked()

        # 锁已释放、无死锁：随后可正常再执行一次检查。
        record = await asyncio.wait_for(
            rt.heartbeat.run_now(task.task_id, actor="user"), timeout=2.0
        )
        assert record.status.value == "completed"
        assert llm.calls == 3


async def test_check02_min_interval_gate_uses_finished_at_for_slow_check(tmp_path: Path) -> None:
    """检查耗时超过最小间隔时，随后到达的重叠触发仍被跳过（按结束时间计算间隔）。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm(
        [
            tool_stream([_report_call(summary="慢检查第一次")]),
            text_stream("完成"),
            text_stream("不应第二次执行"),
        ],
        gates={0},
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, _settings_obj):
        task = await rt.heartbeat.create_task(
            title="慢检查重叠",
            objective="观察",
            exploration_directions=["检查日志"],
            schedule_mode="event",
        )
        trigger1 = await _event(rt, event_id="evt_slow_1", at=clock.now(), task_id=task.task_id)
        first = asyncio.create_task(rt.heartbeat.consume(trigger1))
        await asyncio.wait_for(llm.started[0].wait(), timeout=2.0)

        # 检查仍在运行：时钟推进 6s（超过 min_interval 5s）后再让模型返回。
        clock.advance(6)
        llm.release[0].set()
        outcome1 = await asyncio.wait_for(first, timeout=3.0)
        assert outcome1[0] is TriggerStatus.PROCESSED
        assert llm.calls == 2

        # 同一时刻立刻到达第二个事件触发：finished_at 就在当前时刻，必须被跳过。
        trigger2 = await _event(rt, event_id="evt_slow_2", at=clock.now(), task_id=task.task_id)
        outcome2 = await rt.heartbeat.consume(trigger2)
        assert outcome2 == (TriggerStatus.SKIPPED, "min_interval_active")
        assert llm.calls == 2, "检查耗时超过最小间隔也不得重复执行第二轮"
        detail = rt.heartbeat.describe_task(task.task_id)
        assert detail is not None
        assert len(detail["history"]) == 1


async def test_check02_concurrency_limit_released_after_gated_check(tmp_path: Path) -> None:
    """并发上限：任务 A 运行中任务 B 被限流跳过；A 结束后计数与锁释放，B 可正常执行。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm(
        [text_stream("任务A完成"), text_stream("任务B完成")],
        gates={0},
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, _settings_obj):
        task_a = await rt.heartbeat.create_task(
            title="并发A", objective="观察A", schedule_mode="fixed", interval_seconds=5.0
        )
        task_b = await rt.heartbeat.create_task(
            title="并发B", objective="观察B", schedule_mode="fixed", interval_seconds=5.0
        )
        running = asyncio.create_task(rt.heartbeat.run_now(task_a.task_id, actor="user"))
        await asyncio.wait_for(llm.started[0].wait(), timeout=2.0)

        skipped = await rt.heartbeat.run_now(task_b.task_id, actor="user")
        assert skipped.status.value == "skipped"
        assert skipped.reason == "concurrency_limit"
        assert llm.calls == 1

        llm.release[0].set()
        done_a = await asyncio.wait_for(running, timeout=3.0)
        assert done_a.status.value == "completed"
        assert rt.heartbeat.inflight == frozenset()
        assert not rt.heartbeat._check_lock(task_a.task_id).locked()
        assert not rt.heartbeat._check_lock(task_b.task_id).locked()

        done_b = await asyncio.wait_for(
            rt.heartbeat.run_now(task_b.task_id, actor="user"), timeout=2.0
        )
        assert done_b.status.value == "completed"
        assert llm.calls == 2
