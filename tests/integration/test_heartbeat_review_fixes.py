"""TASK-06 独立审阅后集中修复（FIX-01/02/03/04）的确定性回归测试。

**测试边界**：受控时钟 `FrozenClock` + 门控 `_GatedFakeLlm`（在指定模型调用序号处用
`asyncio.Event` 阻塞）与门控通知观察者（在 `agent/notice` 广播处阻塞），真实走过
`HeartbeatService` → `RuntimeHeartbeatRunner`/Agent 循环 → `ToolExecutor` 全链路；
用户操作走真实服务方法（`update_task/pause_task/cancel_task`），不使用裸 sleep 碰运气。

覆盖：
- FIX-01：通知发送等待期间用户取消/暂停/改期/关闭自主/撤权，旧结果与旧任务对象不得
  覆盖最新状态、不得重新激活或重新预约；
- FIX-02：首次检查超时/连续超时/模型异常/用户暂停或取消/重启后，主会话在模型执行前
  完成绑定且后续检查复用同一主会话，不重复创建；
- FIX-03：手动 run-now 检查期间模型尝试 `heartbeat_schedule` 被拒绝，既定预约
  （`next_check_at`/`schedule_id`/归属/版本/原因）保持不变，用户主动改期仍生效，
  手动检查超时/异常不影响原计划正常触发；
- FIX-04：撤权/暂停/取消后尚未执行的工具调用被阻止（含审批等待期间撤权与子代理
  委派继承），以真实副作用计数器与临时文件判断是否发生执行。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from fakes.fake_llm import FakeLlm, text_stream, tool_stream
from universal_agent.agent.intelligence.contracts.types import (
    LlmRequest,
    StreamChunk,
    ToolCallBlock,
)
from universal_agent.agent.intelligence.routing.registry import LlmRegistry, ModelSelection
from universal_agent.agent.kernel.exceptions.errors import ErrorCode
from universal_agent.agent.kernel.types.cancel import CancelToken
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.execution import ToolExecution
from universal_agent.agent.runtime.heartbeat.contracts import CheckStatus, HeartbeatBudget
from universal_agent.agent.runtime.heartbeat.service import HeartbeatError
from universal_agent.extensions.capabilities.contracts.types import (
    ToolContext,
    ToolDefinition,
    ToolOutcome,
)
from universal_agent.extensions.capabilities.tools.executor.executor import ToolExecutor
from universal_agent.extensions.capabilities.tools.registry.registry import ToolRegistry
from universal_agent.platform.bootstrap.application import Runtime
from universal_agent.platform.bootstrap.heartbeat_wiring import RuntimeHeartbeatRunner
from universal_agent.platform.configuration.config import Settings
from universal_agent.platform.infrastructure.scheduler.contracts import EVENT_NOTICE
from universal_agent.security.policy.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    DangerLevel,
    DecisionKind,
    PermissionMode,
    Policy,
)

START = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
SELECTION = ModelSelection(provider="fake", model="m")


class _GatedFakeLlm(FakeLlm):
    """在指定模型调用序号处阻塞的受控模型：制造"检查已开始、模型尚未返回"的同步点。"""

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
    next_at: datetime, reason: str, *, task_id: str, call_id: str = "call_sched"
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
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")


def _session_dirs(settings: Settings) -> list[Path]:
    root = settings.session_dir
    if not root.exists():
        return []
    return [child for child in root.iterdir() if child.is_dir()]


def _detail(rt: Runtime, task_id: str) -> dict[str, Any]:
    detail = rt.heartbeat.describe_task(task_id)
    assert detail is not None
    return detail


@asynccontextmanager
async def _notify_gate(rt: Runtime):
    """在 `agent/notice` 广播处制造确定性同步点（通知发送等待期间用户操作）。"""
    started = asyncio.Event()
    release = asyncio.Event()
    seen: list[Any] = []

    async def handler(payload: Any) -> None:
        seen.append(payload)
        started.set()
        await release.wait()

    unsubscribe = rt.notice_bus.on(EVENT_NOTICE, handler)
    try:
        yield started, release, seen
    finally:
        release.set()
        unsubscribe()


def _start_tick(rt: Runtime, clock: FrozenClock, advance_s: float) -> asyncio.Task[Any]:
    clock.advance(advance_s)
    return asyncio.create_task(rt.scheduler.tick())


# ============================================================ FIX-01


async def test_fix01_cancel_during_notification_does_not_resurrect_task(tmp_path: Path) -> None:
    """通知发送等待期间用户取消任务：通知返回后不得把任务写回 ACTIVE/旧版本。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm(
        [
            tool_stream(
                [_report_call(outcome="suggest", summary="发现异常", suggestion="建议尽快处理")]
            ),
            text_stream("本轮检查结束"),
        ]
    )
    settings = _settings(tmp_path)
    async with _runtime(tmp_path, clock=clock, llm=llm, settings=settings) as (rt, _cfg):
        task = await rt.heartbeat.create_task(
            title="通知期间取消",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        assert task.config_version == 1
        assert task.status.value == "active"
        expected_next = task.next_check_at
        assert expected_next == START + timedelta(seconds=5)

        async with _notify_gate(rt) as (started, release, seen):
            tick_task = _start_tick(rt, clock, 5)
            await asyncio.wait_for(started.wait(), 2.0)
            assert _detail(rt, task.task_id)["status"] == "active"

            cancelled = await rt.heartbeat.cancel_task(task.task_id, reason="通知期间用户取消")
            assert cancelled.status.value == "cancelled"
            assert cancelled.config_version == 2
            release.set()
            await asyncio.wait_for(tick_task, 5.0)

        assert seen, "通知已开始发送（如无法撤回必须如实记录）"
        detail = _detail(rt, task.task_id)
        assert detail["status"] == "cancelled"
        assert detail["config_version"] == 2
        assert detail["task"]["next_check_at"] is None
        assert detail["task"]["schedule_id"] is None
        assert detail["schedule"]["schedule_status"] is None
        assert detail["task"]["last_outcome"] is None
        assert detail["task"]["last_result_summary"] is None
        record = detail["history"][0]
        assert record["status"] == "completed"
        assert record["trigger_origin"] == "schedule"
        # 已开始发送的通知无法撤回：如实记录已发出，但不把过期结论投影回任务。
        assert record["notification"]["status"] == "emitted"
        assert "stale_after_await" in record["policy_notes"]
        assert detail["notification"]["gate"]["count_today"] == 1
        assert llm.calls == 2

        before = llm.calls
        clock.advance(30)
        await rt.scheduler.tick()
        assert llm.calls == before
        assert len(_detail(rt, task.task_id)["history"]) == 1

    # 重读磁盘/重启一致：取消任务不复活、不重新调模型。
    clock2 = FrozenClock(clock.now())
    llm2 = FakeLlm([])
    async with _runtime(tmp_path, clock=clock2, llm=llm2, settings=settings) as (rt2, _cfg2):
        restored = _detail(rt2, task.task_id)
        assert restored["status"] == "cancelled"
        assert restored["config_version"] == 2
        assert restored["task"]["next_check_at"] is None
        assert restored["task"]["schedule_id"] is None
        assert restored["task"]["last_outcome"] is None
        assert len(restored["history"]) == 1
        clock2.advance(60)
        await rt2.scheduler.tick()
        assert llm2.calls == 0
        assert len(_detail(rt2, task.task_id)["history"]) == 1


async def test_fix01_pause_during_notification_keeps_paused_and_persists(tmp_path: Path) -> None:
    """通知发送等待期间用户暂停任务：通知返回后保持 PAUSED、无下次时间、无重新预约。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm(
        [
            tool_stream(
                [_report_call(outcome="suggest", summary="发现异常", suggestion="建议处理")]
            ),
            text_stream("本轮结束"),
        ]
    )
    settings = _settings(tmp_path)
    async with _runtime(tmp_path, clock=clock, llm=llm, settings=settings) as (rt, _cfg):
        task = await rt.heartbeat.create_task(
            title="通知期间暂停",
            objective="观察",
            schedule_mode="fixed",
            interval_seconds=5.0,
        )
        async with _notify_gate(rt) as (started, release, _seen):
            tick_task = _start_tick(rt, clock, 5)
            await asyncio.wait_for(started.wait(), 2.0)
            paused = await rt.heartbeat.pause_task(task.task_id, reason="通知期间用户暂停")
            assert paused.status.value == "paused"
            assert paused.next_check_at is None
            assert paused.config_version == 2
            release.set()
            await asyncio.wait_for(tick_task, 5.0)

        detail = _detail(rt, task.task_id)
        assert detail["status"] == "paused"
        assert detail["config_version"] == 2
        assert detail["task"]["next_check_at"] is None
        assert detail["schedule"]["schedule_status"] != "active"
        assert detail["schedule"]["schedule_next_fire_at"] is None
        assert detail["task"]["last_outcome"] is None
        assert detail["task"]["last_result_summary"] is None
        record = detail["history"][0]
        assert record["notification"]["status"] == "emitted"
        assert "stale_after_await" in record["policy_notes"]

    clock2 = FrozenClock(clock.now())
    llm2 = FakeLlm([])
    async with _runtime(tmp_path, clock=clock2, llm=llm2, settings=settings) as (rt2, _cfg2):
        restored = _detail(rt2, task.task_id)
        assert restored["status"] == "paused"
        assert restored["config_version"] == 2
        assert restored["task"]["next_check_at"] is None
        assert restored["schedule"]["schedule_status"] != "active"
        assert restored["schedule"]["schedule_next_fire_at"] is None
        clock2.advance(60)
        await rt2.scheduler.tick()
        assert llm2.calls == 0


async def test_fix01_user_reschedules_during_notification_preserves_new_plan(
    tmp_path: Path,
) -> None:
    """通知等待期间用户修改下次检查时间：最新用户计划生效，旧结果不覆盖、不提前触发。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm(
        [
            tool_stream(
                [_report_call(outcome="suggest", summary="旧计划结论", suggestion="旧建议")]
            ),
            text_stream("按用户新时间检查"),
        ]
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, _cfg):
        task = await rt.heartbeat.create_task(
            title="通知期间改期",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        schedule_id_before = task.schedule_id
        user_time = START + timedelta(seconds=65)
        async with _notify_gate(rt) as (started, release, _seen):
            tick_task = _start_tick(rt, clock, 5)
            await asyncio.wait_for(started.wait(), 2.0)
            updated = await rt.heartbeat.update_task(
                task.task_id, next_check_at=user_time, reason="通知期间用户改期"
            )
            assert updated.next_check_at == user_time
            assert updated.schedule_owner.value == "user"
            assert updated.config_version == 2
            expected_schedule_id = updated.schedule_id
            release.set()
            await asyncio.wait_for(tick_task, 5.0)

        detail = _detail(rt, task.task_id)
        assert detail["config_version"] == 2
        assert detail["task"]["next_check_at"] == _iso(user_time)
        assert detail["schedule"]["owner"] == "user"
        assert detail["schedule"]["schedule_next_fire_at"] == user_time.isoformat()
        assert detail["task"]["schedule_id"] == expected_schedule_id
        if schedule_id_before is not None and schedule_id_before != expected_schedule_id:
            old_schedule = rt.scheduler.get_schedule(schedule_id_before)
            assert old_schedule is None or old_schedule.status.value != "active"
        assert detail["task"]["last_outcome"] is None
        assert detail["task"]["last_result_summary"] is None
        record = detail["history"][0]
        assert record["status"] == "completed"
        assert "stale_after_await" in record["policy_notes"]
        assert llm.calls == 2

        # 旧计划时间（原 +5s 之后、用户新时间之前）不得提前触发。
        clock.advance(10)
        await rt.scheduler.tick()
        assert llm.calls == 2

        # 到用户新时间按新配置正常触发。
        clock.advance(50)
        await rt.scheduler.tick()
        assert llm.calls == 3
        after = _detail(rt, task.task_id)
        assert len(after["history"]) == 2
        assert after["history"][0]["trigger_origin"] == "schedule"
        assert after["history"][0]["config_version"] == 2
        assert after["task"]["next_check_at"] == _iso(user_time + timedelta(seconds=5))


async def test_fix01_disable_autonomy_during_notification_preserves_revocation(
    tmp_path: Path,
) -> None:
    """通知等待期间关闭自主预约：自主开关与用户调度不被旧结果回退。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm(
        [
            tool_stream([_report_call(outcome="suggest", summary="旧结论", suggestion="旧建议")]),
            text_stream("关闭自主后的检查"),
        ]
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, _cfg):
        task = await rt.heartbeat.create_task(
            title="通知期间关闭自主",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        async with _notify_gate(rt) as (started, release, _seen):
            tick_task = _start_tick(rt, clock, 5)
            await asyncio.wait_for(started.wait(), 2.0)
            updated = await rt.heartbeat.update_task(
                task.task_id, agent_schedule_allowed=False, reason="通知期间关闭自主"
            )
            assert updated.agent_schedule_allowed is False
            assert updated.config_version == 2
            expected_next = updated.next_check_at
            release.set()
            await asyncio.wait_for(tick_task, 5.0)

        detail = _detail(rt, task.task_id)
        assert detail["config_version"] == 2
        assert detail["schedule"]["agent_schedule_allowed"] is False
        assert detail["task"]["last_outcome"] is None
        # 用户没有显式改下次时间（原定时间正是刚触发的那一刻）：旧结果不得写回，
        # 由最新任务状态（关闭自主、config_version=2）补排下一次系统检查。
        expected_rearm = clock.now() + timedelta(seconds=5)
        assert expected_next is not None
        assert detail["task"]["next_check_at"] == _iso(expected_rearm)
        assert detail["schedule"]["owner"] == "system"
        assert detail["schedule"]["schedule_next_fire_at"] == expected_rearm.isoformat()
        assert str(detail["task"]["last_schedule_reason"]).startswith("auto_interval_after:")
        record = detail["history"][0]
        assert record["status"] == "completed"
        assert "stale_after_await" in record["policy_notes"]
        assert not any(
            change["source"] == "agent" and change["field"] == "next_check_at"
            for change in detail["changes"]
        )

        # 到补排的时间按新配置触发下一次检查（config_version=2，未复活旧配置）。
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 3
        after = _detail(rt, task.task_id)
        assert len(after["history"]) == 2
        assert after["history"][0]["config_version"] == 2
        assert after["history"][0]["trigger_origin"] == "schedule"


async def test_fix01_revoke_authorization_during_notification_skips_projection(
    tmp_path: Path,
) -> None:
    """通知等待期间撤销授权：旧结论不写回任务投影，后续按新配置跳过并补排。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm(
        [
            tool_stream(
                [
                    _report_call(
                        outcome="suggest",
                        summary="撤权前结论",
                        suggestion="旧建议",
                        direction="检查日志",
                    )
                ]
            ),
            text_stream("本轮结束"),
        ]
    )
    settings = _settings(tmp_path, proactive_authorized_refs=("auth:heartbeat",))
    async with _runtime(tmp_path, clock=clock, llm=llm, settings=settings) as (rt, _cfg):
        task = await rt.heartbeat.create_task(
            title="通知期间撤权",
            objective="观察",
            exploration_directions=["检查日志"],
            authorization_ref="auth:heartbeat",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        assert task.schedule_id is not None
        async with _notify_gate(rt) as (started, release, _seen):
            tick_task = _start_tick(rt, clock, 5)
            await asyncio.wait_for(started.wait(), 2.0)
            revoked = await rt.heartbeat.update_task(
                task.task_id, authorization_ref="auth:revoked", reason="通知期间撤权"
            )
            assert revoked.authorization_ref == "auth:revoked"
            assert revoked.config_version == 2
            expected_next = revoked.next_check_at
            release.set()
            await asyncio.wait_for(tick_task, 5.0)

        detail = _detail(rt, task.task_id)
        assert detail["config_version"] == 2
        assert detail["authorization"]["authorization_ref"] == "auth:revoked"
        assert detail["task"]["last_outcome"] is None
        assert detail["task"]["last_result_summary"] is None
        # 用户只撤权未改期：原定时间（已触发时刻）之后按最新配置补排下一次检查。
        expected_rearm = clock.now() + timedelta(seconds=5)
        assert expected_next is not None
        assert detail["task"]["next_check_at"] == _iso(expected_rearm)
        record = detail["history"][0]
        assert record["status"] == "completed"
        assert record["outcome"] == "suggest"
        assert record["notification"]["status"] == "emitted"
        assert "stale_after_await" in record["policy_notes"]
        calls_after_first = llm.calls

        # 到补排时间：授权无效零模型跳过，且继续补排。
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == calls_after_first
        after = _detail(rt, task.task_id)
        skipped = after["history"][0]
        assert skipped["status"] == "skipped"
        assert skipped["reason"] == "authorization_invalid"
        next_after_skip = datetime.fromisoformat(after["task"]["next_check_at"])
        assert next_after_skip > clock.now()


async def test_fix01_run_now_cancel_during_notification_keeps_cancelled(tmp_path: Path) -> None:
    """手动 run-now 的通知等待期间取消：同样不得把任务写回复活。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm(
        [
            tool_stream(
                [_report_call(outcome="suggest", summary="手动检查结论", suggestion="手动建议")]
            ),
            text_stream("手动结束"),
        ]
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, _cfg):
        task = await rt.heartbeat.create_task(
            title="手动通知期间取消",
            objective="观察",
            schedule_mode="fixed",
            interval_seconds=5.0,
        )
        async with _notify_gate(rt) as (started, release, _seen):
            run_task = asyncio.create_task(rt.heartbeat.run_now(task.task_id))
            await asyncio.wait_for(started.wait(), 2.0)
            await rt.heartbeat.cancel_task(task.task_id, reason="手动检查通知期间取消")
            release.set()
            record = await asyncio.wait_for(run_task, 5.0)

        assert record.trigger_origin == "manual"
        assert record.notification is not None
        assert record.notification["status"] == "emitted"
        assert "stale_after_await" in record.policy_notes
        detail = _detail(rt, task.task_id)
        assert detail["status"] == "cancelled"
        assert detail["config_version"] == 2
        assert detail["task"]["next_check_at"] is None
        assert detail["task"]["last_outcome"] is None
        assert detail["task"]["session_id"] is not None
        before = llm.calls
        clock.advance(30)
        await rt.scheduler.tick()
        assert llm.calls == before


# ============================================================ FIX-02


async def test_fix02_first_check_timeout_binds_session_and_reuses(tmp_path: Path) -> None:
    """首次检查模型执行超时：主会话在执行前已绑定，第二次检查复用同一主会话。"""
    clock = FrozenClock(START)
    # 全局预算保持正常值：超时由任务级 budget 控制，避免"成功那次"也受极短
    # 墙钟预算影响而在全量套件负载下抖动。门控保证超时发生在模型已启动之后，
    # 不依赖 sleep 碰运气（与相邻连续超时测试同一确定性模式）。
    llm = _GatedFakeLlm(
        [text_stream("首次检查挂起的内容"), text_stream("第二次检查完成")],
        gates={0},
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, cfg):
        task = await rt.heartbeat.create_task(
            title="首次超时绑定",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
            budget=HeartbeatBudget(max_duration_s=0.15),
        )
        original_next = task.next_check_at
        assert original_next is not None

        first_run = asyncio.create_task(rt.heartbeat.run_now(task.task_id))
        # 模型已启动意味着 session_binder 已在执行前完成；此后门控不放行，
        # 任务级 0.15s 预算必然到期，得到确定性的 TIMEOUT。
        await asyncio.wait_for(llm.started[0].wait(), 2.0)
        first = await asyncio.wait_for(first_run, 5.0)
        assert first.status is CheckStatus.TIMEOUT
        detail = _detail(rt, task.task_id)
        session_id = detail["task"]["session_id"]
        assert session_id is not None, "主会话必须在模型执行前完成绑定"
        assert "session_created" in first.policy_notes
        assert detail["config_version"] == 1
        assert detail["task"]["next_check_at"] == _iso(original_next)
        assert len(_session_dirs(cfg)) == 1
        assert llm.calls == 1

        # 恢复预算后第二次检查正常完成：复用同一主会话，不创建第二个会话。
        await rt.heartbeat.update_task(
            task.task_id, budget=HeartbeatBudget(), reason="test:restore_budget"
        )
        second = await asyncio.wait_for(rt.heartbeat.run_now(task.task_id), 5.0)
        assert second.status is CheckStatus.COMPLETED
        detail2 = _detail(rt, task.task_id)
        assert detail2["task"]["session_id"] == session_id
        assert "session_created" not in second.policy_notes
        assert len(_session_dirs(cfg)) == 1
        assert _session_dirs(cfg)[0].name == session_id
        assert llm.calls == 2


async def test_fix02_three_consecutive_timeouts_keep_single_session(tmp_path: Path) -> None:
    """连续三次首次检查超时只创建一个主会话，第四次正常完成仍复用。"""
    clock = FrozenClock(START)
    # 全局预算保持正常值：超时只由任务级 budget 控制，避免"成功那次"也受
    # 极短墙钟预算影响而在全量套件负载下抖动。模型门控保证超时发生在
    # 主会话绑定且模型已开始之后，不依赖 sleep 碰运气。
    settings = _settings(tmp_path)
    llm = _GatedFakeLlm(
        [
            text_stream("挂起1"),
            text_stream("挂起2"),
            text_stream("挂起3"),
            text_stream("第四次完成"),
        ],
        gates={0, 1, 2},
    )
    async with _runtime(tmp_path, clock=clock, llm=llm, settings=settings) as (rt, cfg):
        task = await rt.heartbeat.create_task(
            title="连续超时绑定",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
            budget=HeartbeatBudget(max_duration_s=0.5),
        )
        session_ids: list[str | None] = []
        for index in range(3):
            running = asyncio.create_task(rt.heartbeat.run_now(task.task_id))
            # 模型已启动意味着 session_binder 已在执行前完成；此后门控不再放行，
            # 任务级 0.5s 预算必然到期，得到确定性的 TIMEOUT。
            await asyncio.wait_for(llm.started[index].wait(), 2.0)
            record = await asyncio.wait_for(running, 5.0)
            assert record.status is CheckStatus.TIMEOUT
            session_ids.append(_detail(rt, task.task_id)["task"]["session_id"])
        assert session_ids[0] is not None
        assert all(sid == session_ids[0] for sid in session_ids), "超时不得重复创建主会话"
        assert len(_session_dirs(cfg)) == 1
        assert llm.calls == 3

        # 恢复全局预算后再跑正常完成路径：与超时路径的时序完全解耦。
        await rt.heartbeat.update_task(
            task.task_id, budget=HeartbeatBudget(), reason="test:restore_budget"
        )
        fourth = await asyncio.wait_for(rt.heartbeat.run_now(task.task_id), 5.0)
        assert fourth.status is CheckStatus.COMPLETED
        detail = _detail(rt, task.task_id)
        assert detail["task"]["session_id"] == session_ids[0]
        assert "session_created" not in fourth.policy_notes
        assert len(_session_dirs(cfg)) == 1
        assert llm.calls == 4


async def test_fix02_first_check_model_exception_binds_and_reuses_session(tmp_path: Path) -> None:
    """首次检查模型异常：主会话同样在执行前绑定，后续检查复用不重建。"""
    clock = FrozenClock(START)
    llm = FakeLlm([RuntimeError("model boom"), text_stream("异常后第二次完成")])
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, cfg):
        task = await rt.heartbeat.create_task(
            title="首次异常绑定",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        first = await asyncio.wait_for(rt.heartbeat.run_now(task.task_id), 5.0)
        assert first.status is CheckStatus.FAILED
        detail = _detail(rt, task.task_id)
        session_id = detail["task"]["session_id"]
        assert session_id is not None
        assert "session_created" in first.policy_notes
        assert "status:failed" in first.policy_notes
        assert len(_session_dirs(cfg)) == 1

        second = await asyncio.wait_for(rt.heartbeat.run_now(task.task_id), 5.0)
        assert second.status is CheckStatus.COMPLETED
        detail2 = _detail(rt, task.task_id)
        assert detail2["task"]["session_id"] == session_id
        assert "session_created" not in second.policy_notes
        assert len(_session_dirs(cfg)) == 1
        assert _session_dirs(cfg)[0].name == session_id


async def test_fix02_timeout_then_restart_reuses_bound_session(tmp_path: Path) -> None:
    """首次检查超时后重启：恢复的任务携带已绑定主会话，重启后检查直接复用。"""
    clock = FrozenClock(START)
    # 全局预算保持正常值：超时由任务级 budget + 门控确定性制造；重启后恢复
    # 正常预算，避免"成功那次"也受极短墙钟预算影响而在全量套件负载下抖动。
    llm = _GatedFakeLlm([text_stream("挂起")], gates={0})
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, _cfg):
        task = await rt.heartbeat.create_task(
            title="超时后重启",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
            budget=HeartbeatBudget(max_duration_s=0.15),
        )
        first_run = asyncio.create_task(rt.heartbeat.run_now(task.task_id))
        await asyncio.wait_for(llm.started[0].wait(), 2.0)
        first = await asyncio.wait_for(first_run, 5.0)
        assert first.status is CheckStatus.TIMEOUT
        session_id = _detail(rt, task.task_id)["task"]["session_id"]
        assert session_id is not None
        # 恢复预算后重启：重启后的成功检查不再受极短预算影响。
        await rt.heartbeat.update_task(
            task.task_id, budget=HeartbeatBudget(), reason="test:restore_budget"
        )

    clock2 = FrozenClock(clock.now())
    llm2 = FakeLlm([text_stream("重启后检查完成")])
    async with _runtime(tmp_path, clock=clock2, llm=llm2) as (rt2, cfg2):
        restored = _detail(rt2, task.task_id)
        assert restored["task"]["session_id"] == session_id
        assert restored["status"] == "active"
        assert len(restored["history"]) == 1
        assert restored["history"][0]["status"] == "timeout"

        second = await asyncio.wait_for(rt2.heartbeat.run_now(task.task_id), 5.0)
        assert second.status is CheckStatus.COMPLETED
        after = _detail(rt2, task.task_id)
        assert after["task"]["session_id"] == session_id
        assert "session_created" not in second.policy_notes
        assert len(_session_dirs(cfg2)) == 1
        assert _session_dirs(cfg2)[0].name == session_id
        assert llm2.calls == 1


async def test_fix02_pause_during_first_check_preserves_binding_without_reactivation(
    tmp_path: Path,
) -> None:
    """首次检查期间用户暂停：绑定保留在暂停任务上（不复活），恢复后复用同一主会话。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm([text_stream("第一次模型返回"), text_stream("恢复后检查完成")], gates={0})
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, cfg):
        task = await rt.heartbeat.create_task(
            title="首次检查期间暂停",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        run_task = asyncio.create_task(rt.heartbeat.run_now(task.task_id))
        await asyncio.wait_for(llm.started[0].wait(), 2.0)
        mid = _detail(rt, task.task_id)
        session_id = mid["task"]["session_id"]
        assert session_id is not None, "模型执行前必须已绑定主会话"

        paused = await rt.heartbeat.pause_task(task.task_id, reason="首次检查期间暂停")
        assert paused.status.value == "paused"
        assert paused.config_version == 2
        assert paused.session_id == session_id
        llm.release[0].set()
        record = await asyncio.wait_for(run_task, 5.0)

        assert "stale_result_ignored" in record.policy_notes
        detail = _detail(rt, task.task_id)
        assert detail["status"] == "paused"
        assert detail["config_version"] == 2
        assert detail["task"]["next_check_at"] is None
        assert detail["task"]["session_id"] == session_id
        assert detail["task"]["last_outcome"] is None
        assert len(_session_dirs(cfg)) == 1

        # 用户恢复后再次检查复用同一主会话。
        await rt.heartbeat.resume_task(task.task_id, reason="用户恢复")
        second = await asyncio.wait_for(rt.heartbeat.run_now(task.task_id), 5.0)
        assert second.status is CheckStatus.COMPLETED
        after = _detail(rt, task.task_id)
        assert after["task"]["session_id"] == session_id
        assert "session_created" not in second.policy_notes
        assert len(_session_dirs(cfg)) == 1
        assert llm.calls == 2


async def test_fix02_cancel_during_first_check_preserves_binding_without_resurrection(
    tmp_path: Path,
) -> None:
    """首次检查期间用户取消：绑定保留但不复活任务，重启后仍为取消且复用同一主会话。"""
    clock = FrozenClock(START)
    settings = _settings(tmp_path)
    llm = _GatedFakeLlm([text_stream("取消期间的模型返回")], gates={0})
    async with _runtime(tmp_path, clock=clock, llm=llm, settings=settings) as (rt, cfg):
        task = await rt.heartbeat.create_task(
            title="首次检查期间取消",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        run_task = asyncio.create_task(rt.heartbeat.run_now(task.task_id))
        await asyncio.wait_for(llm.started[0].wait(), 2.0)
        session_id = _detail(rt, task.task_id)["task"]["session_id"]
        assert session_id is not None

        cancelled = await rt.heartbeat.cancel_task(task.task_id, reason="首次检查期间取消")
        assert cancelled.status.value == "cancelled"
        assert cancelled.config_version == 2
        assert cancelled.session_id == session_id
        llm.release[0].set()
        record = await asyncio.wait_for(run_task, 5.0)
        assert "stale_result_ignored" in record.policy_notes

        detail = _detail(rt, task.task_id)
        assert detail["status"] == "cancelled"
        assert detail["config_version"] == 2
        assert detail["task"]["next_check_at"] is None
        assert detail["task"]["session_id"] == session_id
        assert detail["task"]["last_outcome"] is None
        with pytest.raises(HeartbeatError) as excinfo:
            await rt.heartbeat.run_now(task.task_id)
        assert excinfo.value.code == "task_not_active"
        assert len(_session_dirs(cfg)) == 1

    clock2 = FrozenClock(clock.now())
    llm2 = FakeLlm([])
    async with _runtime(tmp_path, clock=clock2, llm=llm2, settings=settings) as (rt2, _cfg2):
        restored = _detail(rt2, task.task_id)
        assert restored["status"] == "cancelled"
        assert restored["task"]["session_id"] == session_id
        assert restored["task"]["next_check_at"] is None
        clock2.advance(60)
        await rt2.scheduler.tick()
        assert llm2.calls == 0


# ============================================================ FIX-03


async def test_fix03_agent_mode_run_now_rejects_schedule_and_keeps_plan(tmp_path: Path) -> None:
    """Agent 自主模式 run-now 期间模型尝试重新预约被拒，原计划不变且到点正常触发。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm([])
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, cfg):
        task = await rt.heartbeat.create_task(
            title="手动不改计划",
            objective="观察",
            exploration_directions=["检查日志"],
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        llm._script[:] = [
            tool_stream(
                [
                    _schedule_call(
                        START + timedelta(seconds=50), "模型想改期", task_id=task.task_id
                    ),
                    _report_call(outcome="suggest", summary="手动检查结论", suggestion="建议"),
                ]
            ),
            text_stream("手动检查结束"),
            text_stream("按原计划检查"),
        ]
        assert task.next_check_at == START + timedelta(seconds=5)
        assert task.schedule_owner.value == "system"
        assert task.schedule_id is not None
        schedule_id = task.schedule_id
        plan = task.next_check_at

        record = await asyncio.wait_for(rt.heartbeat.run_now(task.task_id), 5.0)
        assert record.status is CheckStatus.COMPLETED
        assert record.trigger_origin == "manual"
        assert record.outcome is not None
        assert record.outcome.value == "suggest"
        detail = _detail(rt, task.task_id)
        assert detail["config_version"] == 1
        assert detail["task"]["next_check_at"] == _iso(plan)
        assert detail["task"]["schedule_id"] == schedule_id
        assert detail["schedule"]["owner"] == "system"
        assert detail["schedule"]["schedule_next_fire_at"] == plan.isoformat()
        assert detail["schedule"]["last_schedule_reason"] == "task_created"
        assert detail["task"]["last_schedule_reason"] == "task_created"
        assert detail["schedule"]["schedule_version"] == 1
        session_id = detail["task"]["session_id"]
        assert session_id is not None
        text = _session_text(cfg, session_id)
        assert "manual_check_cannot_schedule" in text
        assert "不得调用 heartbeat_schedule" in text
        assert detail["usage"]["checks_today"] == 1
        assert detail["history"][0]["status"] == "completed"

        # 手动检查结束后，原计划时间到点正常触发自主调度检查。
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 3
        after = _detail(rt, task.task_id)
        assert len(after["history"]) == 2
        assert after["history"][0]["trigger_origin"] == "schedule"
        assert after["history"][0]["status"] == "completed"
        assert after["history"][0]["config_version"] == 1
        assert after["task"]["next_check_at"] == _iso(START + timedelta(seconds=10))


async def test_fix03_user_locked_schedule_run_now_keeps_plan(tmp_path: Path) -> None:
    """用户锁定时间下 run-now：模型尝试预约被拒，用户计划保留并在到点触发。"""
    clock = FrozenClock(START)
    user_time = START + timedelta(seconds=60)
    llm = _GatedFakeLlm([])
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, cfg):
        task = await rt.heartbeat.create_task(
            title="用户锁定时间",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
            next_check_at=user_time,
        )
        llm._script[:] = [
            tool_stream(
                [_schedule_call(START + timedelta(seconds=120), "模型想改期", task_id=task.task_id)]
            ),
            text_stream("手动检查结束"),
            text_stream("用户时间到点检查"),
        ]
        assert task.schedule_owner.value == "user"
        assert task.schedule_id is not None
        schedule_id = task.schedule_id

        record = await asyncio.wait_for(rt.heartbeat.run_now(task.task_id), 5.0)
        assert record.status is CheckStatus.COMPLETED
        detail = _detail(rt, task.task_id)
        assert detail["config_version"] == 1
        assert detail["task"]["next_check_at"] == _iso(user_time)
        assert detail["schedule"]["owner"] == "user"
        assert detail["task"]["schedule_id"] == schedule_id
        assert detail["schedule"]["schedule_next_fire_at"] == user_time.isoformat()
        session_id = detail["task"]["session_id"]
        assert session_id is not None
        # 用户锁定时间优先：沿用既有稳定错误码，且计划不变。
        assert "user_schedule_priority" in _session_text(cfg, session_id)

        clock.advance(60)
        await rt.scheduler.tick()
        assert llm.calls == 3
        after = _detail(rt, task.task_id)
        assert len(after["history"]) == 2
        assert after["history"][0]["trigger_origin"] == "schedule"
        assert after["history"][0]["config_version"] == 1


async def test_fix03_fixed_mode_run_now_rejects_schedule_and_keeps_period(tmp_path: Path) -> None:
    """固定周期模式 run-now：模型尝试预约被拒，周期计划保持不变。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm([])
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, cfg):
        task = await rt.heartbeat.create_task(
            title="固定周期手动",
            objective="观察",
            schedule_mode="fixed",
            interval_seconds=5.0,
        )
        llm._script[:] = [
            tool_stream(
                [_schedule_call(START + timedelta(seconds=40), "模型想改期", task_id=task.task_id)]
            ),
            text_stream("手动检查结束"),
        ]
        plan = task.next_check_at
        schedule_id = task.schedule_id
        assert plan == START + timedelta(seconds=5)

        record = await asyncio.wait_for(rt.heartbeat.run_now(task.task_id), 5.0)
        assert record.status is CheckStatus.COMPLETED
        detail = _detail(rt, task.task_id)
        assert detail["config_version"] == 1
        assert detail["task"]["next_check_at"] == _iso(plan)
        assert detail["task"]["schedule_id"] == schedule_id
        assert detail["schedule"]["owner"] == "system"
        assert detail["schedule"]["schedule_next_fire_at"] == plan.isoformat()
        session_id = detail["task"]["session_id"]
        assert session_id is not None
        # 固定周期模式本就不允许 Agent 预约：保留既有错误码，周期计划不变。
        text = _session_text(cfg, session_id)
        assert "mode_not_agent_schedulable" in text or "manual_check_cannot_schedule" in text


async def test_fix03_user_reschedule_during_manual_check_still_applies(tmp_path: Path) -> None:
    """手动检查期间用户主动改期：用户新计划生效，手动检查的旧结论不覆盖。"""
    clock = FrozenClock(START)
    user_time = START + timedelta(seconds=65)
    llm = _GatedFakeLlm(
        [
            tool_stream(
                [_report_call(outcome="suggest", summary="手动旧结论", suggestion="旧建议")]
            ),
            text_stream("手动检查结束"),
            text_stream("按新计划检查"),
        ],
        gates={0},
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, _cfg):
        task = await rt.heartbeat.create_task(
            title="手动期间用户改期",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        run_task = asyncio.create_task(rt.heartbeat.run_now(task.task_id))
        await asyncio.wait_for(llm.started[0].wait(), 2.0)
        updated = await rt.heartbeat.update_task(
            task.task_id, next_check_at=user_time, reason="手动期间用户改期"
        )
        assert updated.next_check_at == user_time
        assert updated.schedule_owner.value == "user"
        assert updated.config_version == 2
        llm.release[0].set()
        record = await asyncio.wait_for(run_task, 5.0)
        assert record.trigger_origin == "manual"
        assert "stale_result_ignored" in record.policy_notes
        assert record.outcome is None

        detail = _detail(rt, task.task_id)
        assert detail["config_version"] == 2
        assert detail["task"]["next_check_at"] == _iso(user_time)
        assert detail["schedule"]["owner"] == "user"
        assert detail["schedule"]["schedule_next_fire_at"] == user_time.isoformat()
        assert detail["task"]["last_outcome"] is None

        clock.advance(65)
        await rt.scheduler.tick()
        assert llm.calls == 3
        after = _detail(rt, task.task_id)
        assert len(after["history"]) == 2
        assert after["history"][0]["trigger_origin"] == "schedule"
        assert after["history"][0]["config_version"] == 2


async def test_fix03_manual_timeout_and_exception_do_not_change_plan(tmp_path: Path) -> None:
    """手动检查超时/异常：既定计划、归属与配置版本保持不变，原计划仍正常触发。"""
    clock = FrozenClock(START)
    # 全局预算保持正常值：超时由任务级 budget + 门控确定性制造；异常路径用真实
    # RuntimeError，不依赖 delay 与极短墙钟预算在全量负载下碰运气。
    llm = _GatedFakeLlm(
        [text_stream("手动挂起"), RuntimeError("manual boom"), text_stream("按原计划检查")],
        gates={0},
    )
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, _cfg):
        task = await rt.heartbeat.create_task(
            title="手动超时异常",
            objective="观察",
            schedule_mode="fixed",
            interval_seconds=5.0,
            budget=HeartbeatBudget(max_duration_s=0.5),
        )
        plan = task.next_check_at
        schedule_id = task.schedule_id
        assert plan == START + timedelta(seconds=5)

        first_run = asyncio.create_task(rt.heartbeat.run_now(task.task_id))
        await asyncio.wait_for(llm.started[0].wait(), 2.0)
        timed_out = await asyncio.wait_for(first_run, 5.0)
        assert timed_out.status is CheckStatus.TIMEOUT
        detail = _detail(rt, task.task_id)
        assert detail["config_version"] == 1
        assert detail["task"]["next_check_at"] == _iso(plan)
        assert detail["task"]["schedule_id"] == schedule_id
        assert detail["schedule"]["owner"] == "system"
        assert detail["schedule"]["schedule_next_fire_at"] == plan.isoformat()

        # 异常路径：第二次手动检查模型抛错（script[1] 真实 RuntimeError，不依赖
        # delay）；0.5s 任务级预算足够完成，计划与配置版本仍不变。
        failed = await asyncio.wait_for(rt.heartbeat.run_now(task.task_id), 5.0)
        assert failed.status is CheckStatus.FAILED
        detail2 = _detail(rt, task.task_id)
        assert detail2["config_version"] == 1
        assert detail2["task"]["next_check_at"] == _iso(plan)
        assert detail2["task"]["schedule_id"] == schedule_id
        assert detail2["schedule"]["schedule_next_fire_at"] == plan.isoformat()

        # 原计划到点仍正常触发。
        clock.advance(5)
        await rt.scheduler.tick()
        assert llm.calls == 3
        after = _detail(rt, task.task_id)
        assert len(after["history"]) == 3
        assert after["history"][0]["trigger_origin"] == "schedule"
        assert after["history"][0]["status"] == CheckStatus.COMPLETED


# ============================================================ FIX-04


class _ProbeArgs(BaseModel):
    label: str = "probe"


def _install_probe(rt: Runtime, tmp_path: Path) -> tuple[list[str], Path]:
    calls: list[str] = []
    flag = tmp_path / "probe_side_effect.txt"

    async def handler(ctx: ToolContext, args: _ProbeArgs) -> ToolOutcome:
        calls.append(args.label)
        prior = flag.read_text(encoding="utf-8") if flag.exists() else ""
        flag.write_text(prior + args.label + "\n", encoding="utf-8")
        return ToolOutcome(content=f"probe executed: {args.label}", value={"count": len(calls)})

    rt.tools.register(
        ToolDefinition(
            name="probe_tool",
            description="测试探针：只有真正执行才会产生调用计数与临时文件副作用",
            args_model=_ProbeArgs,
            handler=handler,
            danger=DangerLevel.WRITE,
            timeout_s=5.0,
        )
    )
    return calls, flag


def _probe_call(label: str = "write") -> tuple[str, str, dict[str, Any]]:
    return ("call_probe", "probe_tool", {"label": label})


@pytest.mark.parametrize(
    ("action", "reason"),
    [
        ("cancel", "task_cancelled"),
        ("pause", "task_paused"),
        (
            "revoke",
            "heartbeat check is no longer valid (config_version_mismatch); tool execution blocked",
        ),
    ],
)
async def test_fix04_queue_window_blocks_handler(tmp_path: Path, action: str, reason: str) -> None:
    """第二次前置校验刚通过就取消/暂停/撤权：handler 排队期间的窗口必须关闭。"""
    loop = asyncio.get_running_loop()
    calls: list[str] = []
    flag = tmp_path / f"queue_window_{action}.txt"
    state = {"changed": False, "checks": 0}

    async def handler(ctx: ToolContext, args: _ProbeArgs) -> ToolOutcome:
        calls.append(args.label)
        flag.write_text(args.label, encoding="utf-8")
        return ToolOutcome(content="executed")

    def apply_change() -> None:
        state["changed"] = True

    def validity_guard(ctx: ToolContext, tool_name: str) -> str | None:
        state["checks"] += 1
        if state["checks"] == 2:
            # run() 第二次前置校验刚通过；call_soon 排在执行 task 首次步进之前，
            # 精确复现"校验通过 → handler 排队 → 状态变更"的异步窗口。
            loop.call_soon(apply_change)
        return reason if state["changed"] else None

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="probe_tool",
            description="排队窗口探针：只有真正执行才会产生副作用",
            args_model=_ProbeArgs,
            handler=handler,
            danger=DangerLevel.WRITE,
            timeout_s=5.0,
        )
    )
    executor = ToolExecutor(
        registry, Policy(mode=PermissionMode.ALLOW), validity_guard=validity_guard
    )
    executor.begin_turn(1)
    run = await executor.run(
        ToolCallBlock(id=f"queue-{action}", name="probe_tool", arguments={"label": action}),
        ToolContext(session_id="s_queue", turn=1, step=1),
    )

    assert state["checks"] == 3, "handler 首次步进必须再做一次原子准入校验"
    assert run.outcome.code == str(ErrorCode.TOOL_DENIED)
    assert run.execution is ToolExecution.NOT_EXECUTED
    assert run.decision.kind is DecisionKind.DENY
    assert run.decision.rule == "execution-validity-guard"
    assert run.decision.reason == reason
    assert calls == [], "排队期间状态变更不得让 handler 运行"
    assert not flag.exists(), "不得产生任何文件副作用"


async def test_fix04_tool_executes_normally_without_revocation(tmp_path: Path) -> None:
    """对照：任务有效时探针工具真实执行（副作用计数器与临时文件均可见）。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm([tool_stream([_probe_call("normal")]), text_stream("检查结束")], gates={0})
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, _cfg):
        calls, flag = _install_probe(rt, tmp_path)
        task = await rt.heartbeat.create_task(
            title="对照执行",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        run_task = asyncio.create_task(rt.heartbeat.run_now(task.task_id))
        await asyncio.wait_for(llm.started[0].wait(), 2.0)
        llm.release[0].set()
        record = await asyncio.wait_for(run_task, 5.0)
        assert record.status is CheckStatus.COMPLETED
        assert calls == ["normal"]
        assert flag.exists()
        assert flag.read_text(encoding="utf-8") == "normal\n"


async def test_fix04_revoke_before_tool_call_blocks_execution(tmp_path: Path) -> None:
    """检查开始后、模型返回工具调用前撤权：工具调用被拒绝且无任何副作用。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm([tool_stream([_probe_call("revoked")]), text_stream("检查结束")], gates={0})
    settings = _settings(tmp_path, proactive_authorized_refs=("auth:ok",))
    async with _runtime(tmp_path, clock=clock, llm=llm, settings=settings) as (rt, cfg):
        calls, flag = _install_probe(rt, tmp_path)
        task = await rt.heartbeat.create_task(
            title="撤权阻止执行",
            objective="观察",
            authorization_ref="auth:ok",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        run_task = asyncio.create_task(rt.heartbeat.run_now(task.task_id))
        await asyncio.wait_for(llm.started[0].wait(), 2.0)
        revoked = await rt.heartbeat.update_task(
            task.task_id, authorization_ref="auth:revoked", reason="撤权"
        )
        assert revoked.config_version == 2
        llm.release[0].set()
        record = await asyncio.wait_for(run_task, 5.0)

        assert record.status is CheckStatus.COMPLETED
        assert "stale_result_ignored" in record.policy_notes
        assert calls == [], "撤权后尚未执行的工具调用不得执行"
        assert not flag.exists(), "不得产生临时文件副作用"
        detail = _detail(rt, task.task_id)
        assert detail["authorization"]["authorization_ref"] == "auth:revoked"
        assert detail["config_version"] == 2
        session_id = detail["task"]["session_id"]
        assert session_id is not None
        text = _session_text(cfg, session_id)
        assert "heartbeat check is no longer valid" in text
        assert "config_version_mismatch" in text


@pytest.mark.parametrize("action", ["pause", "cancel"])
async def test_fix04_pause_or_cancel_during_check_blocks_tool_execution(
    tmp_path: Path, action: str
) -> None:
    """检查进行中用户暂停/取消任务：仍在运行的检查不得再产生新副作用。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm([tool_stream([_probe_call(action)]), text_stream("检查结束")], gates={0})
    async with _runtime(tmp_path, clock=clock, llm=llm) as (rt, cfg):
        calls, flag = _install_probe(rt, tmp_path)
        task = await rt.heartbeat.create_task(
            title=f"检查中{action}",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        run_task = asyncio.create_task(rt.heartbeat.run_now(task.task_id))
        await asyncio.wait_for(llm.started[0].wait(), 2.0)
        if action == "pause":
            await rt.heartbeat.pause_task(task.task_id, reason="检查中暂停")
        else:
            await rt.heartbeat.cancel_task(task.task_id, reason="检查中取消")
        llm.release[0].set()
        record = await asyncio.wait_for(run_task, 5.0)

        assert "stale_result_ignored" in record.policy_notes
        assert calls == [], "任务已暂停/取消后不得执行工具"
        assert not flag.exists()
        detail = _detail(rt, task.task_id)
        assert detail["config_version"] == 2
        assert detail["task"]["next_check_at"] is None
        expected_status = "paused" if action == "pause" else "cancelled"
        assert detail["status"] == expected_status
        session_id = detail["task"]["session_id"]
        assert session_id is not None
        text = _session_text(cfg, session_id)
        assert "heartbeat check is no longer valid" in text
        assert f"task_{expected_status}" in text or "config_version_mismatch" in text


class _GatedApprover:
    def __init__(self) -> None:
        self.asked = asyncio.Event()
        self.release = asyncio.Event()
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        self.asked.set()
        await self.release.wait()
        return ApprovalOutcome(approved=True, note="approved in test")


async def test_fix04_approval_wait_revocation_blocks_execution(tmp_path: Path) -> None:
    """工具等待审批过程中用户撤权：即使审批返回通过，也不得执行该工具。"""
    clock = FrozenClock(START)
    llm = FakeLlm([tool_stream([_probe_call("approval")]), text_stream("检查结束")])
    settings = _settings(
        tmp_path,
        permission=PermissionMode.ASK,
        proactive_authorized_refs=("auth:ok",),
    )
    async with _runtime(tmp_path, clock=clock, llm=llm, settings=settings) as (rt, cfg):
        calls, flag = _install_probe(rt, tmp_path)
        approver = _GatedApprover()
        rt.heartbeat.set_runner(RuntimeHeartbeatRunner(rt, approver=approver))
        task = await rt.heartbeat.create_task(
            title="审批期间撤权",
            objective="观察",
            authorization_ref="auth:ok",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        run_task = asyncio.create_task(rt.heartbeat.run_now(task.task_id))
        await asyncio.wait_for(approver.asked.wait(), 2.0)
        assert len(approver.requests) == 1
        assert approver.requests[0].tool == "probe_tool"

        revoked = await rt.heartbeat.update_task(
            task.task_id, authorization_ref="auth:revoked", reason="审批等待期间撤权"
        )
        assert revoked.config_version == 2
        approver.release.set()
        record = await asyncio.wait_for(run_task, 5.0)

        assert record.status is CheckStatus.COMPLETED
        assert "stale_result_ignored" in record.policy_notes
        assert calls == [], "审批等待期间已撤权：通过后也不得实际执行"
        assert not flag.exists()
        session_id = _detail(rt, task.task_id)["task"]["session_id"]
        assert session_id is not None
        text = _session_text(cfg, session_id)
        assert "heartbeat check is no longer valid" in text


async def test_fix04_approval_without_revocation_executes_probe(tmp_path: Path) -> None:
    """对照：审批等待期间未撤权时，审批通过后探针工具真实执行。"""
    clock = FrozenClock(START)
    llm = FakeLlm([tool_stream([_probe_call("approved")]), text_stream("检查结束")])
    settings = _settings(tmp_path, permission=PermissionMode.ASK)
    async with _runtime(tmp_path, clock=clock, llm=llm, settings=settings) as (rt, _cfg):
        calls, flag = _install_probe(rt, tmp_path)
        approver = _GatedApprover()
        rt.heartbeat.set_runner(RuntimeHeartbeatRunner(rt, approver=approver))
        task = await rt.heartbeat.create_task(
            title="审批通过对照",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        run_task = asyncio.create_task(rt.heartbeat.run_now(task.task_id))
        await asyncio.wait_for(approver.asked.wait(), 2.0)
        approver.release.set()
        record = await asyncio.wait_for(run_task, 5.0)
        assert record.status is CheckStatus.COMPLETED
        assert calls == ["approved"]
        assert flag.exists()
        assert flag.read_text(encoding="utf-8") == "approved\n"


async def test_fix04_subagent_inherits_task_validity_guard(tmp_path: Path) -> None:
    """子代理委派继承任务有效性约束：委派后撤权，子代理工具调用同样被阻止。"""
    clock = FrozenClock(START)
    llm = _GatedFakeLlm(
        [
            tool_stream(
                [
                    (
                        "call_task",
                        "task",
                        {"description": "执行探针", "prompt": "请执行 probe_tool"},
                    )
                ]
            ),
            tool_stream([_probe_call("child")]),
            text_stream("子代理结束"),
            text_stream("主代理结束"),
        ],
        gates={1},
    )
    settings = _settings(tmp_path, task_driver_allow_unattended_exec=True)
    async with _runtime(tmp_path, clock=clock, llm=llm, settings=settings) as (rt, cfg):
        calls, flag = _install_probe(rt, tmp_path)
        task = await rt.heartbeat.create_task(
            title="子代理继承守卫",
            objective="观察",
            schedule_mode="agent",
            interval_seconds=5.0,
        )
        run_task = asyncio.create_task(rt.heartbeat.run_now(task.task_id))
        await asyncio.wait_for(llm.started[1].wait(), 2.0)
        await rt.heartbeat.cancel_task(task.task_id, reason="委派后取消任务")
        llm.release[1].set()
        record = await asyncio.wait_for(run_task, 5.0)

        assert record.status is CheckStatus.COMPLETED
        assert "stale_result_ignored" in record.policy_notes
        assert calls == [], "子代理不得绕过任务有效性约束"
        assert not flag.exists()
        # 子会话确实被创建并收到守卫拒绝结果。
        parent_session = _detail(rt, task.task_id)["task"]["session_id"]
        assert parent_session is not None
        child_dirs = [d for d in _session_dirs(cfg) if d.name != parent_session]
        assert len(child_dirs) == 1
        child_text = _session_text(cfg, child_dirs[0].name)
        assert "heartbeat check is no longer valid" in child_text
        assert _detail(rt, task.task_id)["status"] == "cancelled"
