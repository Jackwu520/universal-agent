"""P1-C2 `OrchestrationService` 单元测试。

覆盖：计划落成任务 DAG + 记录落盘、冲突拒绝、批次图校验纯函数、波次驱动（顺序波次 /
并发上限 / 成功收尾 / 失败重试 / 达上限失败）、控制面（start / pause / resume / stop /
retry / unsupported）、重启加载（running → interrupted，保留 attempts/reports）、
批次上报与越界识别、shutdown 清理。

全部用真实 `UnifiedTaskService` 临时文件 + fake spawner：fake spawner 对齐真实 spawner
的步骤绑定语义（`start_step(session_id=child)` → 成功返回 / 失败 `fail_step`），用
`asyncio.Event` 控制完成顺序，不靠真实 sleep 等待。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from universal_agent.bootstrap.orchestration_wiring import (
    ORCHESTRATIONS_DIRNAME,
    OrchestrationService,
    validate_batches,
)
from universal_agent.kernel.clock import SystemClock
from universal_agent.kernel.task import (
    PlanMode,
    PlanStepStatus,
    TaskCategory,
    UnifiedTaskStatus,
)
from universal_agent.subagent.tools import SubagentRequest, SubagentResult
from universal_agent.task.service import UnifiedTaskService

SESSION = "s_orch_parent"
DATA_DIRNAME = "data"


def _tasks(tmp_path: Path) -> UnifiedTaskService:
    return UnifiedTaskService(tmp_path / "tasks.json", clock=SystemClock())


def _service(tmp_path: Path, tasks: UnifiedTaskService) -> OrchestrationService:
    return OrchestrationService(tasks=tasks, data_dir=tmp_path / DATA_DIRNAME, clock=SystemClock())


def _batch(
    batch_id: str,
    *,
    title: str | None = None,
    spec: str = "按说明修改代码并上报",
    owns: tuple[str, ...] = (),
    depends_on: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "id": batch_id,
        "title": title or f"批次 {batch_id}",
        "spec": spec,
        "owns": list(owns),
        "depends_on": list(depends_on),
    }


def _policy(**overrides: Any) -> dict[str, Any]:
    policy: dict[str, Any] = {"max_parallel": 2, "max_attempts": 2, "auto_run": False}
    policy.update(overrides)
    return policy


def _record_file(tmp_path: Path, orch_id: str) -> dict[str, Any]:
    path = tmp_path / DATA_DIRNAME / ORCHESTRATIONS_DIRNAME / f"{orch_id}.json"
    raw: Any = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


async def _until(predicate: Callable[[], bool], *, rounds: int = 4000) -> None:
    """零延时让步直到条件成立（不按墙钟轮询）；超轮次直接失败。"""
    for _ in range(rounds):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("条件未在预期轮次内成立")


async def _settle(rounds: int = 10) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


def _driver_done_or_gone(service: OrchestrationService, orch_id: str) -> bool:
    driver = service._drivers.get(orch_id)
    return driver is None or driver.done()


async def _wait_done(service: OrchestrationService, orch_id: str) -> dict[str, Any]:
    driver = service._drivers.get(orch_id)
    if driver is not None:
        await asyncio.wait_for(asyncio.shield(driver), timeout=3.0)
    payload = service.status(session_id=SESSION, orchestration_id=orch_id)
    assert payload["ok"] is True
    return payload


class FakeSpawner:
    """对齐真实 spawner 步骤语义的假派发器：`start_step` 绑定子会话，失败调 `fail_step`。"""

    def __init__(
        self,
        tasks: UnifiedTaskService,
        *,
        outcomes: dict[str, list[str]] | None = None,
        gates: dict[str, list[asyncio.Event]] | None = None,
    ) -> None:
        self.tasks = tasks
        self.outcomes = outcomes or {}
        self.gates = gates or {}
        self.arrived: dict[str, list[asyncio.Event]] = {}
        self.calls: list[SubagentRequest] = []
        self.active = 0
        self.max_active = 0
        self._counts: dict[str, int] = {}

    def gate(self, batch_id: str, attempt: int = 1) -> asyncio.Event:
        gates = self.gates.setdefault(batch_id, [])
        while len(gates) < attempt:
            gates.append(asyncio.Event())
        return gates[attempt - 1]

    def arrive_event(self, batch_id: str, attempt: int = 1) -> asyncio.Event:
        events = self.arrived.setdefault(batch_id, [])
        while len(events) < attempt:
            events.append(asyncio.Event())
        return events[attempt - 1]

    def _abort(self, task_id: str, batch_id: str) -> None:
        task = self.tasks.get(task_id)
        if task is None:
            return
        step = next((item for item in task.plan.steps if item.id == batch_id), None)
        if step is None or step.status is not PlanStepStatus.RUNNING:
            return
        with contextlib.suppress(Exception):
            self.tasks.fail_step(task_id, batch_id, "子代理被取消")

    async def __call__(self, request: SubagentRequest, cancel: Any) -> SubagentResult:
        batch_id = str(request.step_id or "")
        count = self._counts.get(batch_id, 0) + 1
        self._counts[batch_id] = count
        child_id = f"child-{batch_id}-{count}"
        parent = self.tasks.current_for_session(request.parent_session)
        assert parent is not None
        self.tasks.start_step(parent.id, batch_id, session_id=child_id)
        self.calls.append(request)
        self.arrive_event(batch_id, count).set()
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            gates = self.gates.get(batch_id)
            if gates and count <= len(gates):
                await gates[count - 1].wait()
            plan = list(self.outcomes.get(batch_id, ["ok"]))
            verdict = plan[count - 1] if count <= len(plan) else plan[-1]
            if verdict == "ok":
                return SubagentResult(
                    session_id=child_id,
                    text=f"{batch_id} 完成（第 {count} 次）",
                    reason="completed",
                    steps=1,
                )
            reason = f"{batch_id} 失败（第 {count} 次）"
            self.tasks.fail_step(parent.id, batch_id, reason)
            return SubagentResult(
                session_id=child_id, text="", reason="failed", steps=1, error=reason
            )
        except asyncio.CancelledError:
            self._abort(parent.id, batch_id)
            raise
        finally:
            self.active -= 1


# —— plan 与持久化 ——


async def test_plan_creates_task_dag_persists_record_and_returns_fields(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    result = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="重构模块",
        goal="先改 a 再改 b",
        batches=[
            _batch("a", title="改 a", owns=("src/a/**",)),
            _batch("b", title="改 b", owns=("src/b/**",), depends_on=("a",)),
        ],
        policy=_policy(),
        spawner=None,
    )
    assert result["ok"] is True
    assert result["started"] is False
    assert result["auto_run"] is False
    assert result["status"] == "idle"
    orch_id = result["orchestration_id"]
    task_id = result["task_id"]
    assert orch_id.startswith("orch_")
    assert task_id.startswith("orch-task-")
    assert result["batches"] == ["a", "b"]
    assert result["policy"] == {"max_parallel": 2, "max_attempts": 2, "auto_run": False}

    task = tasks.get(task_id)
    assert task is not None
    assert task.status is UnifiedTaskStatus.ACTIVE
    assert task.category is TaskCategory.MULTI_STEP
    assert task.links.primary_session_id == SESSION
    assert task.links.workspace == str(tmp_path)
    assert task.plan.mode is PlanMode.DAG
    assert [(step.id, step.title, step.depends_on) for step in task.plan.steps] == [
        ("a", "改 a", ()),
        ("b", "改 b", ("a",)),
    ]
    assert task.history[-1].action == "set_plan"
    assert task.history[-1].reason == "orchestration_plan"

    record = _record_file(tmp_path, orch_id)
    assert record["orchestration_id"] == orch_id
    assert record["task_id"] == task_id
    assert record["session_id"] == SESSION
    assert record["workspace"] == str(tmp_path)
    assert record["status"] == "idle"
    assert record["attempts"] == {}
    assert record["reports"] == {}
    assert record["last_error"] == ""
    assert [batch["id"] for batch in record["batches"]] == ["a", "b"]
    assert record["batches"][0]["owns"] == ["src/a/**"]

    status = service.status(session_id=SESSION)
    assert status["ok"] is True
    assert status["orchestration_id"] == orch_id
    assert status["task_id"] == task_id
    assert status["status"] == "idle"
    assert status["task_status"] == "active"
    assert status["title"] == "重构模块"
    assert [batch["status"] for batch in status["batches"]] == ["pending", "pending"]
    assert status["batches"][0]["owns"] == ["src/a/**"]
    assert status["batches"][1]["depends_on"] == ["a"]
    assert status["batches"][0]["session_id"] == ""
    assert status["batches"][0]["report"] is None

    # 未找到 / 不属于当前会话：都不泄露别的会话存在性。
    assert service.status(session_id=SESSION, orchestration_id="orch_missing")["code"] == (
        "not_found"
    )
    assert service.status(session_id="s_other")["code"] == "not_found"
    assert service.status(session_id="s_other", orchestration_id=orch_id)["code"] == "not_found"


async def test_plan_autofills_batch_ids_when_omitted(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    result = await service.plan(
        session_id=SESSION,
        workspace="",
        title="自动补 id",
        goal="g",
        batches=[{"title": "一", "spec": "做一"}, {"title": "二", "spec": "做二"}],
        policy=_policy(),
        spawner=None,
    )
    assert result["ok"] is True
    assert result["batches"] == ["b1", "b2"]
    task = tasks.get(result["task_id"])
    assert task is not None
    assert [step.id for step in task.plan.steps] == ["b1", "b2"]
    assert task.links.workspace == ""


async def test_plan_conflicts_when_session_has_active_orchestration(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    first = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="第一条",
        goal="g",
        batches=[_batch("a")],
        policy=_policy(),
        spawner=None,
    )
    assert first["ok"] is True
    second = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="第二条",
        goal="g",
        batches=[_batch("x")],
        policy=_policy(),
        spawner=None,
    )
    assert second["ok"] is False
    assert second["code"] == "conflict"
    assert first["orchestration_id"] in second["error"]
    assert "进行中的编排" in second["error"]
    assert len(tasks.list_tasks()) == 1


async def test_plan_conflicts_when_session_has_existing_active_task(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    existing = tasks.create("t-existing", "已有任务", "目标", session_id=SESSION)
    assert existing.status is UnifiedTaskStatus.ACTIVE
    result = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="编排",
        goal="g",
        batches=[_batch("a")],
        policy=_policy(),
        spawner=None,
    )
    assert result["ok"] is False
    assert result["code"] == "conflict"
    assert "t-existing" in result["error"]
    assert "已有活动任务" in result["error"]
    assert len(tasks.list_tasks()) == 1


async def test_plan_auto_run_without_spawner_stays_idle(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    result = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="自动运行",
        goal="g",
        batches=[_batch("a")],
        policy=_policy(auto_run=True),
        spawner=None,
    )
    assert result["ok"] is True
    assert result["auto_run"] is True
    assert result["started"] is False
    assert result["status"] == "idle"
    assert "auto_run=true" in result["note"]
    assert "没有可用的子代理派发通道" in result["note"]
    status = service.status(session_id=SESSION, orchestration_id=result["orchestration_id"])
    assert status["status"] == "idle"
    assert status["last_error"] == ""


# —— 批次图校验纯函数 ——


def test_validate_batches_autofills_ids_and_normalizes() -> None:
    normalized = validate_batches(
        [
            {"title": "一", "spec": "做一"},
            {
                "id": "z",
                "title": " 二 ",
                "spec": " 做二 ",
                "owns": [" src\\a\\ ", "docs/*.md"],
                "depends_on": ["b1", "b1"],
            },
        ]
    )
    assert [item["id"] for item in normalized] == ["b1", "z"]
    assert normalized[1]["title"] == "二"
    assert normalized[1]["spec"] == "做二"
    assert normalized[1]["owns"] == ["src/a/", "docs/*.md"]
    assert normalized[1]["depends_on"] == ["b1"]
    assert normalized[0]["owns"] == []
    assert normalized[0]["depends_on"] == []


def test_validate_batches_rejects_duplicate_ids_and_unknown_dependencies() -> None:
    with pytest.raises(ValueError, match="不能重复"):
        validate_batches(
            [
                {"id": "a", "title": "一", "spec": "s"},
                {"id": "a", "title": "二", "spec": "s"},
            ]
        )
    with pytest.raises(ValueError, match="不存在的批次"):
        validate_batches([{"id": "a", "title": "一", "spec": "s", "depends_on": ["ghost"]}])
    with pytest.raises(ValueError, match="不能依赖自身"):
        validate_batches([{"id": "a", "title": "一", "spec": "s", "depends_on": ["a"]}])


def test_validate_batches_rejects_cycles() -> None:
    with pytest.raises(ValueError, match="成环"):
        validate_batches(
            [
                {"id": "a", "title": "一", "spec": "s", "depends_on": ["b"]},
                {"id": "b", "title": "二", "spec": "s", "depends_on": ["a"]},
            ]
        )


def test_validate_batches_rejects_too_many_batches_and_bad_own_patterns() -> None:
    too_many = [{"id": f"x{i}", "title": "t", "spec": "s"} for i in range(13)]
    with pytest.raises(ValueError, match="最多 12"):
        validate_batches(too_many)
    with pytest.raises(ValueError, match="至少需要 1 个批次"):
        validate_batches([])
    with pytest.raises(ValueError, match="不能包含"):
        validate_batches([{"id": "a", "title": "t", "spec": "s", "owns": ["../etc/**"]}])
    with pytest.raises(ValueError, match="相对工作区"):
        validate_batches([{"id": "a", "title": "t", "spec": "s", "owns": ["/abs/**"]}])


def test_validate_batches_requires_dependency_order_for_overlapping_owns() -> None:
    with pytest.raises(ValueError, match="owns 有交叉"):
        validate_batches(
            [
                {"id": "a", "title": "一", "spec": "s", "owns": ["src/**"]},
                {"id": "b", "title": "二", "spec": "s", "owns": ["src/a.py"]},
            ]
        )
    # 有（传递）依赖顺序时允许交叉：并发写同一文件的归因问题被依赖消解。
    ok = validate_batches(
        [
            {"id": "a", "title": "一", "spec": "s", "owns": ["src/**"]},
            {"id": "b", "title": "二", "spec": "s", "owns": ["src/a.py"], "depends_on": ["a"]},
            {"id": "c", "title": "三", "spec": "s", "owns": ["src/b.py"], "depends_on": ["b"]},
        ]
    )
    assert [item["id"] for item in ok] == ["a", "b", "c"]


# —— 驱动 ——


async def test_driver_dispatches_dependent_batches_in_waves(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    spawner = FakeSpawner(tasks)
    spawner.gate("a")
    planned = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="分波编排",
        goal="先 a 后 b/c",
        batches=[
            _batch("a", owns=("src/a/**",)),
            _batch("b", depends_on=("a",), owns=("src/b/**",)),
            _batch("c", depends_on=("a",)),
        ],
        policy=_policy(),
        spawner=None,
    )
    orch_id = planned["orchestration_id"]
    started = await service.control(session_id=SESSION, action="start", spawner=spawner)
    assert started["ok"] is True
    assert started["changed"] is True
    assert started["status"] == "running"

    await asyncio.wait_for(spawner.arrive_event("a", 1).wait(), timeout=2.0)
    await _settle()
    # b/c 依赖 a：a 未完成前不得派发。
    assert [call.step_id for call in spawner.calls] == ["a"]
    first = spawner.calls[0]
    assert first.parent_session == SESSION
    assert first.step_id == "a"
    assert first.owns == ("src/a/**",)
    assert first.readonly is False
    assert first.turn == 0
    assert first.title.startswith("编排 a")
    assert "orchestration_report" in first.prompt
    assert "src/a/**" in first.prompt
    pending = service.status(session_id=SESSION, orchestration_id=orch_id)
    assert [batch["status"] for batch in pending["batches"]] == ["running", "pending", "pending"]

    spawner.gate("a").set()
    payload = await _wait_done(service, orch_id)
    assert payload["status"] == "completed"
    assert payload["last_error"] == ""
    assert [call.step_id for call in spawner.calls] == ["a", "b", "c"]
    read_only = spawner.calls[2]
    assert read_only.owns == ()
    assert read_only.readonly is True

    assert [batch["status"] for batch in payload["batches"]] == ["done", "done", "done"]
    assert [batch["attempts"] for batch in payload["batches"]] == [1, 1, 1]
    assert payload["batches"][0]["session_id"] == "child-a-1"
    assert payload["batches"][1]["session_id"] == "child-b-1"

    task = tasks.get(planned["task_id"])
    assert task is not None
    assert all(step.status is PlanStepStatus.DONE for step in task.plan.steps)
    assert [step.id for step in task.plan.steps] == ["a", "b", "c"]
    assert task.progress == 1.0
    record = _record_file(tmp_path, orch_id)
    assert record["status"] == "completed"
    assert record["attempts"] == {"a": 1, "b": 1, "c": 1}
    assert record["last_error"] == ""


async def test_driver_marks_completed_without_faking_verification(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    spawner = FakeSpawner(tasks)
    planned = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="并行两批",
        goal="g",
        batches=[_batch("a", owns=("src/a/**",)), _batch("b", owns=("src/b/**",))],
        policy=_policy(max_parallel=2, auto_run=True),
        spawner=spawner,
    )
    assert planned["ok"] is True
    assert planned["started"] is True
    assert planned["status"] == "running"
    orch_id = planned["orchestration_id"]
    payload = await _wait_done(service, orch_id)
    assert payload["status"] == "completed"
    assert payload["task_status"] == "active"
    task = tasks.get(planned["task_id"])
    assert task is not None
    assert task.status is UnifiedTaskStatus.ACTIVE
    assert task.verification is not None
    assert task.verification.verified is False
    assert "awaiting user verification" in task.verification.reason
    assert task.verification.evidence == (SESSION,)
    assert all(step.status is PlanStepStatus.DONE for step in task.plan.steps)
    # 所有步骤 DONE 后不再派发任何新批次。
    await _settle()
    assert len(spawner.calls) == 2


async def test_driver_respects_max_parallel(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    spawner = FakeSpawner(tasks)
    spawner.gate("a")
    spawner.gate("b")
    planned = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="并发上限",
        goal="g",
        batches=[
            _batch("a", owns=("src/a/**",)),
            _batch("b", owns=("src/b/**",)),
            _batch("c", owns=("src/c/**",)),
        ],
        policy=_policy(max_parallel=2),
        spawner=None,
    )
    orch_id = planned["orchestration_id"]
    started = await service.control(session_id=SESSION, action="start", spawner=spawner)
    assert started["ok"] is True
    await asyncio.wait_for(spawner.arrive_event("a", 1).wait(), timeout=2.0)
    await asyncio.wait_for(spawner.arrive_event("b", 1).wait(), timeout=2.0)
    await _settle()
    assert [call.step_id for call in spawner.calls] == ["a", "b"]
    assert spawner.active == 2
    assert spawner.max_active == 2

    # 释放 a 后空出一个槽位，才派发 c；任何时刻并发不超过上限。
    spawner.gate("a").set()
    await asyncio.wait_for(spawner.arrive_event("c", 1).wait(), timeout=2.0)
    assert [call.step_id for call in spawner.calls] == ["a", "b", "c"]
    assert spawner.max_active <= 2

    spawner.gate("b").set()
    payload = await _wait_done(service, orch_id)
    assert payload["status"] == "completed"
    assert spawner.max_active == 2


async def test_driver_fails_when_attempts_exhausted_and_task_blocked(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    spawner = FakeSpawner(tasks, outcomes={"a": ["fail"]})
    planned = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="失败收尾",
        goal="g",
        batches=[_batch("a", owns=("src/a/**",))],
        policy=_policy(max_attempts=1, auto_run=True),
        spawner=spawner,
    )
    orch_id = planned["orchestration_id"]
    payload = await _wait_done(service, orch_id)
    assert payload["status"] == "failed"
    assert payload["task_status"] == "blocked"
    assert payload["batches"][0]["status"] == "failed"
    assert payload["batches"][0]["attempts"] == 1
    assert "批次 a" in payload["last_error"]
    assert "失败" in payload["last_error"]
    assert len(spawner.calls) == 1
    task = tasks.get(planned["task_id"])
    assert task is not None
    assert task.status is UnifiedTaskStatus.BLOCKED
    step = task.plan.steps[0]
    assert step.status is PlanStepStatus.FAILED
    assert step.failure is not None
    assert "失败（第 1 次）" in step.failure
    record = _record_file(tmp_path, orch_id)
    assert record["status"] == "failed"
    assert record["attempts"] == {"a": 1}


async def test_driver_retries_failed_batch_then_succeeds(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    spawner = FakeSpawner(tasks, outcomes={"a": ["fail", "ok"]})
    planned = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="自动重试",
        goal="g",
        batches=[_batch("a", owns=("src/a/**",))],
        policy=_policy(max_attempts=2, auto_run=True),
        spawner=spawner,
    )
    orch_id = planned["orchestration_id"]
    payload = await _wait_done(service, orch_id)
    assert payload["status"] == "completed"
    assert payload["task_status"] == "active"
    assert payload["batches"][0]["status"] == "done"
    assert payload["batches"][0]["attempts"] == 2
    assert [call.step_id for call in spawner.calls] == ["a", "a"]
    assert payload["batches"][0]["session_id"] == "child-a-2"
    task = tasks.get(planned["task_id"])
    assert task is not None
    assert task.plan.steps[0].status is PlanStepStatus.DONE
    assert "第 2 次" in (task.plan.steps[0].result or "")
    record = _record_file(tmp_path, orch_id)
    assert record["status"] == "completed"
    assert record["attempts"] == {"a": 2}


# —— 控制面 ——


async def test_control_pause_stops_new_dispatch_and_resume_continues(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    spawner = FakeSpawner(tasks)
    spawner.gate("a")
    planned = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="暂停恢复",
        goal="g",
        batches=[
            _batch("a", owns=("src/a/**",)),
            _batch("b", depends_on=("a",), owns=("src/b/**",)),
        ],
        policy=_policy(),
        spawner=None,
    )
    orch_id = planned["orchestration_id"]
    await service.control(session_id=SESSION, action="start", spawner=spawner)
    await asyncio.wait_for(spawner.arrive_event("a", 1).wait(), timeout=2.0)

    paused = await service.control(session_id=SESSION, action="pause", spawner=spawner)
    assert paused["ok"] is True
    assert paused["changed"] is True
    assert paused["status"] == "paused"
    again = await service.control(session_id=SESSION, action="pause", spawner=spawner)
    assert again["ok"] is True
    assert again["changed"] is False
    assert again["status"] == "paused"

    # 在跑的 a 收尾后不再派发 b（暂停在波次之间生效）。
    spawner.gate("a").set()
    await _until(
        lambda: (
            service.status(session_id=SESSION, orchestration_id=orch_id)["batches"][0]["status"]
            == "done"
        )
    )
    await _settle()
    assert [call.step_id for call in spawner.calls] == ["a"]
    during = service.status(session_id=SESSION, orchestration_id=orch_id)
    assert during["status"] == "paused"
    assert [batch["status"] for batch in during["batches"]] == ["done", "pending"]
    # 不调用任务 pause：统一任务本身仍为 active（只暂停编排派发）。
    task = tasks.get(planned["task_id"])
    assert task is not None
    assert task.status is UnifiedTaskStatus.ACTIVE

    resumed = await service.control(session_id=SESSION, action="resume", spawner=spawner)
    assert resumed["ok"] is True
    assert resumed["changed"] is True
    assert resumed["status"] == "running"
    payload = await _wait_done(service, orch_id)
    assert payload["status"] == "completed"
    assert [call.step_id for call in spawner.calls] == ["a", "b"]
    assert [batch["status"] for batch in payload["batches"]] == ["done", "done"]


async def test_control_stop_cancels_task_and_marks_stopped(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    spawner = FakeSpawner(tasks)
    spawner.gate("a")
    planned = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="停止编排",
        goal="g",
        batches=[_batch("a", owns=("src/a/**",)), _batch("b", depends_on=("a",))],
        policy=_policy(),
        spawner=None,
    )
    orch_id = planned["orchestration_id"]
    await service.control(session_id=SESSION, action="start", spawner=spawner)
    await asyncio.wait_for(spawner.arrive_event("a", 1).wait(), timeout=2.0)

    stopped = await service.control(
        session_id=SESSION, action="stop", reason="用户停止", spawner=spawner
    )
    assert stopped["ok"] is True
    assert stopped["changed"] is True
    assert stopped["status"] == "stopped"
    await _until(lambda: _driver_done_or_gone(service, orch_id))
    payload = service.status(session_id=SESSION, orchestration_id=orch_id)
    assert payload["status"] == "stopped"
    assert payload["task_status"] == "cancelled"
    # 取消会把未完成步骤（RUNNING/PENDING）统一置 FAILED。
    assert [batch["status"] for batch in payload["batches"]] == ["failed", "failed"]
    task = tasks.get(planned["task_id"])
    assert task is not None
    assert task.status is UnifiedTaskStatus.CANCELLED
    # 停止后不再派发任何新批次。
    await _settle()
    assert [call.step_id for call in spawner.calls] == ["a"]

    # 终态幂等；completed 之前不能再次 start。
    again = await service.control(session_id=SESSION, action="stop", spawner=spawner)
    assert again["ok"] is True
    assert again["changed"] is False
    restarted = await service.control(session_id=SESSION, action="start", spawner=spawner)
    assert restarted["ok"] is False
    assert restarted["code"] == "conflict"
    assert "终态" in restarted["error"]
    record = _record_file(tmp_path, orch_id)
    assert record["status"] == "stopped"


async def test_control_retry_resets_failed_batch_and_redispatches(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    spawner = FakeSpawner(tasks, outcomes={"a": ["fail", "ok"], "b": ["ok"]})
    planned = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="重试失败批次",
        goal="g",
        batches=[_batch("a", owns=("src/a/**",)), _batch("b", owns=("src/b/**",))],
        policy=_policy(max_attempts=1, auto_run=True),
        spawner=spawner,
    )
    orch_id = planned["orchestration_id"]
    failed = await _wait_done(service, orch_id)
    assert failed["status"] == "failed"
    statuses = {batch["id"]: batch["status"] for batch in failed["batches"]}
    assert statuses == {"a": "failed", "b": "done"}
    assert failed["batches"][0]["attempts"] == 1

    # 未知批次 / 缺失 batch_id 的 retry 明确拒绝。
    unknown = await service.control(
        session_id=SESSION, action="retry", batch_id="ghost", spawner=spawner
    )
    assert unknown["ok"] is False
    assert unknown["code"] == "invalid"
    missing = await service.control(
        session_id=SESSION, action="retry", batch_id="", spawner=spawner
    )
    assert missing["ok"] is False
    assert missing["code"] == "invalid"

    retried = await service.control(
        session_id=SESSION, action="retry", batch_id="a", reason="修好再跑", spawner=spawner
    )
    assert retried["ok"] is True
    assert retried["changed"] is True
    assert retried["status"] == "running"
    assert retried["batch_id"] == "a"
    assert retried["attempts"] == 1
    payload = await _wait_done(service, orch_id)
    assert payload["status"] == "completed"
    assert [call.step_id for call in spawner.calls].count("a") == 2
    by_id = {batch["id"]: batch for batch in payload["batches"]}
    assert by_id["a"]["status"] == "done"
    assert by_id["a"]["attempts"] == 2
    assert by_id["b"]["status"] == "done"
    assert by_id["b"]["attempts"] == 1
    task = tasks.get(planned["task_id"])
    assert task is not None
    assert all(step.status is PlanStepStatus.DONE for step in task.plan.steps)
    record = _record_file(tmp_path, orch_id)
    assert record["status"] == "completed"
    assert record["attempts"] == {"a": 2, "b": 1}


async def test_control_start_requires_spawner_and_unsupported_actions_rejected(
    tmp_path: Path,
) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    planned = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="控制面错误",
        goal="g",
        batches=[_batch("a")],
        policy=_policy(),
        spawner=None,
    )
    orch_id = planned["orchestration_id"]
    blocked = await service.control(session_id=SESSION, action="start", spawner=None)
    assert blocked["ok"] is False
    assert blocked["code"] == "blocked"
    assert "子代理派发通道" in blocked["error"]

    for action in ("skip", "update_batch", "answer", "resolve_arbitration"):
        result = await service.control(session_id=SESSION, action=action, spawner=None)
        assert result["ok"] is False
        assert result["code"] == "unsupported"
        assert f"暂不支持 action={action}" in result["error"]
        assert "MVP 仅支持 start/pause/resume/stop/retry" in result["error"]

    # 别的会话不能操作本会话的编排（不泄露存在性）。
    foreign = await service.control(session_id="s_other", action="pause", spawner=None)
    assert foreign["ok"] is False
    assert foreign["code"] == "not_found"
    # 只有 idle 的记录不能 pause / resume。
    not_running = await service.control(session_id=SESSION, action="pause", spawner=None)
    assert not_running["ok"] is False
    assert not_running["code"] == "conflict"
    not_paused = await service.control(session_id=SESSION, action="resume", spawner=None)
    assert not_paused["ok"] is False
    assert not_paused["code"] == "conflict"
    assert service.status(session_id=SESSION, orchestration_id=orch_id)["status"] == "idle"


# —— 重启加载 / 上报 / 清理 ——


async def test_restart_marks_running_record_interrupted_and_keeps_attempts_reports(
    tmp_path: Path,
) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    spawner = FakeSpawner(tasks)
    spawner.gate("b")
    planned = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="重启恢复",
        goal="g",
        batches=[
            _batch("a", owns=("src/a/**",)),
            _batch("b", depends_on=("a",), owns=("src/b/**",)),
        ],
        policy=_policy(auto_run=True),
        spawner=spawner,
    )
    orch_id = planned["orchestration_id"]
    await asyncio.wait_for(spawner.arrive_event("b", 1).wait(), timeout=2.0)
    # a 已完成（attempts 已落盘），b 正在子会话 child-b-1 中运行。
    assert spawner.calls[0].step_id == "a"
    reported = await service.report(
        session_id="child-b-1",
        batch_id="b",
        status="done",
        changed_files=["src/b/x.py"],
        notes="改完 b",
        blocking_issue="",
    )
    assert reported["ok"] is True
    assert reported["owned"] is True
    assert _record_file(tmp_path, orch_id)["status"] == "running"

    # 模拟进程重启：新建服务读同一 data_dir。
    reloaded = _service(tmp_path, tasks)
    status = reloaded.status(session_id=SESSION)
    assert status["ok"] is True
    assert status["orchestration_id"] == orch_id
    assert status["status"] == "interrupted"
    assert status["last_error"] == "driver lost on process restart"
    by_id = {batch["id"]: batch for batch in status["batches"]}
    assert by_id["a"]["attempts"] == 1
    assert by_id["b"]["status"] == "running"
    assert by_id["b"]["report"] is not None
    assert by_id["b"]["report"]["status"] == "done"
    assert by_id["b"]["report"]["changed_files"] == 1
    assert by_id["b"]["report"]["out_of_owns"] == 0
    record = _record_file(tmp_path, orch_id)
    assert record["status"] == "interrupted"
    assert record["attempts"] == {"a": 1}
    assert record["reports"]["b"]["changed_files"] == ["src/b/x.py"]
    await service.shutdown()
    await reloaded.shutdown()


async def test_report_records_batch_session_and_flags_out_of_owns(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    spawner = FakeSpawner(tasks)
    spawner.gate("a")
    planned = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="批次上报",
        goal="g",
        batches=[_batch("a", owns=("src/a/**", "docs/*.md"))],
        policy=_policy(auto_run=True),
        spawner=spawner,
    )
    orch_id = planned["orchestration_id"]
    await asyncio.wait_for(spawner.arrive_event("a", 1).wait(), timeout=2.0)

    result = await service.report(
        session_id="child-a-1",
        batch_id="a",
        status="done",
        changed_files=["./src/a/x.py", "src\\a\\y.py", "src/b/z.py", "README.md"],
        notes="做了 a",
        blocking_issue="",
    )
    assert result["ok"] is True
    assert result["recorded"] is True
    assert result["batch_id"] == "a"
    assert result["status"] == "done"
    assert result["changed_files"] == ["src/a/x.py", "src/a/y.py", "src/b/z.py", "README.md"]
    assert result["out_of_owns"] == ["src/b/z.py", "README.md"]
    assert result["owned"] is False

    status = service.status(session_id=SESSION, orchestration_id=orch_id)
    summary = status["batches"][0]["report"]
    assert summary["status"] == "done"
    assert summary["notes"] == "做了 a"
    assert summary["out_of_owns"] == 2
    assert summary["changed_files"] == 4

    # 全部在 owns 内 → owned=True、out_of_owns 为空；报告不推进步骤状态。
    owned = await service.report(
        session_id="child-a-1",
        batch_id="a",
        status="blocked",
        changed_files=["src/a/x.py"],
        notes="缺依赖",
        blocking_issue="等接口",
    )
    assert owned["ok"] is True
    assert owned["owned"] is True
    assert owned["out_of_owns"] == []
    status = service.status(session_id=SESSION, orchestration_id=orch_id)
    assert status["batches"][0]["status"] == "running"
    assert status["batches"][0]["report"]["status"] == "blocked"
    assert status["batches"][0]["report"]["blocking_issue"] == "等接口"
    assert status["batches"][0]["report"]["out_of_owns"] == 0

    spawner.gate("a").set()
    payload = await _wait_done(service, orch_id)
    assert payload["status"] == "completed"


async def test_report_denied_for_parent_or_wrong_batch(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    spawner = FakeSpawner(tasks)
    spawner.gate("a")
    planned = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="上报鉴权",
        goal="g",
        batches=[_batch("a", owns=("src/a/**",)), _batch("b", depends_on=("a",))],
        policy=_policy(auto_run=True),
        spawner=spawner,
    )
    orch_id = planned["orchestration_id"]
    await asyncio.wait_for(spawner.arrive_event("a", 1).wait(), timeout=2.0)

    parent = await service.report(
        session_id=SESSION,
        batch_id="a",
        status="done",
        changed_files=[],
        notes="",
        blocking_issue="",
    )
    assert parent["ok"] is False
    assert parent["code"] == "denied"
    assert "只有编排批次的子会话可以上报" in parent["error"]

    intruder = await service.report(
        session_id="s_intruder",
        batch_id="a",
        status="done",
        changed_files=[],
        notes="",
        blocking_issue="",
    )
    assert intruder["ok"] is False
    assert intruder["code"] == "denied"

    wrong_batch = await service.report(
        session_id="child-a-1",
        batch_id="b",
        status="done",
        changed_files=[],
        notes="",
        blocking_issue="",
    )
    assert wrong_batch["ok"] is False
    assert wrong_batch["code"] == "denied"
    assert "绑定的是批次 a" in wrong_batch["error"]
    assert _record_file(tmp_path, orch_id)["reports"] == {}
    await service.shutdown()


async def test_shutdown_cancels_driver_and_marks_interrupted(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path)
    service = _service(tmp_path, tasks)
    spawner = FakeSpawner(tasks)
    spawner.gate("a")
    planned = await service.plan(
        session_id=SESSION,
        workspace=str(tmp_path),
        title="关闭清理",
        goal="g",
        batches=[_batch("a", owns=("src/a/**",))],
        policy=_policy(auto_run=True),
        spawner=spawner,
    )
    orch_id = planned["orchestration_id"]
    await asyncio.wait_for(spawner.arrive_event("a", 1).wait(), timeout=2.0)
    await service.shutdown()
    payload = service.status(session_id=SESSION, orchestration_id=orch_id)
    assert payload["status"] == "interrupted"
    assert payload["last_error"] != ""
    assert "取消" in payload["last_error"] or "resume" in payload["last_error"]
    assert payload["batches"][0]["status"] == "failed"
    assert service._drivers == {}
    assert service._controls == {}
    # 再次 shutdown 幂等。
    await service.shutdown()
    record = _record_file(tmp_path, orch_id)
    assert record["status"] == "interrupted"
