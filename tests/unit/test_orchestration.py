"""多智能体编排任务层（P0）单测：完成协议纯逻辑 + SQLite 状态迁移。"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from universal_agent.orchestration import core as orch
from universal_agent.orchestration.store import DB_FILE_NAME, OrchestrationStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OrchestrationStore]:
    instance = OrchestrationStore(tmp_path / "data")
    try:
        yield instance
    finally:
        instance.close()


def _run(store: OrchestrationStore, session_id: str = "s1") -> dict[str, Any]:
    return store.ensure_run(session_id, objective="完成目标")


def _start(
    store: OrchestrationStore,
    run_id: str,
    task_id: str,
    *,
    participant: str = "cli:a",
    session_id: str = "s1",
    mode: str = "readonly",
    worktree: str | None = None,
) -> dict[str, Any]:
    return store.start_dispatch(
        run_id,
        task_id,
        session_id=session_id,
        participant=participant,
        mode=mode,
        worktree=worktree,
    )


# —— 完成协议（纯逻辑） ——


def test_parse_and_split_worker_report() -> None:
    text = (
        "先说结论\n"
        "===WORKER_REPORT===\n"
        "outcome: succeeded\n"
        "summary: 改好了\n"
        "files: a.py, b.py, a.py\n"
        "===END==="
    )
    visible, report = orch.split_worker_report(text)
    assert visible == "先说结论"
    assert report == orch.WorkerReport(
        outcome="succeeded", summary="改好了", files=("a.py", "b.py")
    )
    assert orch.parse_worker_report(text) == report

    # 中文冒号与空 files 也可解析。
    chinese = "===WORKER_REPORT===\noutcome：failed\nsummary：缺依赖\nfiles：\n===END==="
    parsed = orch.parse_worker_report(chinese)
    assert parsed is not None
    assert parsed.outcome == "failed" and parsed.summary == "缺依赖" and parsed.files == ()

    # 无收尾块 / outcome 非法：不剥离原文、不算完成。
    assert orch.split_worker_report("没有收尾块") == ("没有收尾块", None)
    bad = "正文\n===WORKER_REPORT===\noutcome: done\n===END==="
    assert orch.parse_worker_report(bad) is None
    assert orch.split_worker_report(bad) == (bad, None)

    # 多个收尾块时以最后一个为准。
    multi = (
        "===WORKER_REPORT===\noutcome: failed\nsummary: 旧\n===END===\n"
        "===WORKER_REPORT===\noutcome: succeeded\nsummary: 新\n===END==="
    )
    picked = orch.parse_worker_report(multi)
    assert picked is not None and picked.outcome == "succeeded" and picked.summary == "新"


def test_plan_settlement_matrix() -> None:
    ok = orch.plan_settlement(
        orch.WorkerReport(outcome="succeeded", summary="done"), "completed", failure_count=2
    )
    assert ok.dispatch_status == "completed" and ok.task_status == "completed"
    assert ok.outcome == "succeeded" and ok.last_failure is None
    assert ok.message_type == "worker_done" and ok.failure_increment is False

    failed = orch.plan_settlement(
        orch.WorkerReport(outcome="failed", summary="没做完"), "completed", failure_count=0
    )
    assert failed.dispatch_status == "failed" and failed.outcome == "failed"
    assert failed.task_status == "ready" and failed.failure_increment is True
    assert failed.last_failure == orch.FAILURE_WORKER_FAILED

    tripped = orch.plan_settlement(
        orch.WorkerReport(outcome="failed", summary="又挂了"), "completed", failure_count=2
    )
    assert tripped.task_status == "failed" and tripped.failure_increment is True

    blocked = orch.plan_settlement(
        orch.WorkerReport(outcome="blocked", summary="等确认"), "completed", failure_count=2
    )
    assert blocked.dispatch_status == "failed" and blocked.outcome is None
    assert blocked.task_status == "blocked" and blocked.message_type == "escalation"
    assert blocked.failure_increment is False and blocked.last_failure == orch.FAILURE_ESCALATION

    unreported = orch.plan_settlement(None, "completed", failure_count=0)
    assert unreported.dispatch_status == "failed" and unreported.message_type == "status"
    assert unreported.last_failure == orch.FAILURE_UNREPORTED
    assert unreported.task_status == "ready" and unreported.failure_increment is True

    aborted = orch.plan_settlement(None, "aborted", failure_count=2)
    assert aborted.dispatch_status == "failed" and aborted.task_status == "ready"
    assert aborted.failure_increment is False and aborted.last_failure == orch.FAILURE_ABORTED

    escalated = orch.plan_settlement(None, "blocked", failure_count=0)
    assert escalated.task_status == "blocked" and escalated.message_type == "escalation"
    assert escalated.failure_increment is False and escalated.last_failure == orch.FAILURE_BLOCKED

    lost = orch.plan_settlement(None, "lost", failure_count=0)
    assert lost.last_failure == orch.FAILURE_LOST and lost.failure_increment is True
    assert lost.task_status == "ready" and lost.message_type == "status"

    errored = orch.plan_settlement(None, "error", failure_count=0)
    assert errored.last_failure == orch.FAILURE_ERROR and errored.failure_increment is True

    timed_out = orch.plan_settlement(None, "timeout", failure_count=0)
    assert timed_out.last_failure == orch.FAILURE_TIMEOUT and timed_out.failure_increment is True
    assert timed_out.task_status == "ready" and timed_out.message_type == "status"
    stalled = orch.plan_settlement(None, "stalled", failure_count=2)
    assert stalled.last_failure == orch.FAILURE_STALLED and stalled.task_status == "failed"


def test_classify_liveness_and_duration() -> None:
    base = "2026-01-01T00:00:00+00:00"
    assert (
        orch.classify_liveness(
            created_at=base,
            last_heartbeat_at=None,
            now="2026-01-01T00:00:04+00:00",
            timeout_s=3600,
            stall_s=5,
        )
        == orch.LIVENESS_OK
    )
    # 超过无心跳阈值但未超总时限 → stalled；心跳推进后恢复。
    assert (
        orch.classify_liveness(
            created_at=base,
            last_heartbeat_at=base,
            now="2026-01-01T00:00:05+00:00",
            timeout_s=3600,
            stall_s=5,
        )
        == orch.LIVENESS_STALLED
    )
    assert (
        orch.classify_liveness(
            created_at=base,
            last_heartbeat_at="2026-01-01T00:00:05+00:00",
            now="2026-01-01T00:00:06+00:00",
            timeout_s=3600,
            stall_s=5,
        )
        == orch.LIVENESS_OK
    )
    # 总时长超限优先判 timeout（即使心跳还算新鲜）。
    assert (
        orch.classify_liveness(
            created_at=base,
            last_heartbeat_at="2026-01-01T00:00:09+00:00",
            now="2026-01-01T00:00:10+00:00",
            timeout_s=10,
            stall_s=100,
        )
        == orch.LIVENESS_TIMEOUT
    )
    # 时间戳脏/缺失按存活处理（fail-open）。
    assert (
        orch.classify_liveness(
            created_at="坏", last_heartbeat_at=None, now=base, timeout_s=1, stall_s=1
        )
        == orch.LIVENESS_OK
    )

    assert (
        orch.duration_seconds("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:02.500+00:00") == 2.5
    )
    assert orch.duration_seconds("坏时间", base) == 0.0
    assert orch.duration_seconds(base, None) == 0.0
    # 倒序按 0 计。
    assert orch.duration_seconds("2026-01-01T00:00:02+00:00", base) == 0.0


def test_ids_deps_and_run_status() -> None:
    assert orch.valid_id("t-1_a") and not orch.valid_id("bad.id") and not orch.valid_id("")
    assert orch.new_id("dsp").startswith("dsp_")
    assert orch.deps_satisfied([], {}) is True
    assert orch.deps_satisfied(["a"], {"a": "completed"}) is True
    assert orch.deps_satisfied(["a"], {"a": "ready"}) is False
    assert orch.deps_satisfied(["a"], {}) is False

    assert orch.run_status_for([]) == "active"
    assert orch.run_status_for(["completed"]) == "completed"
    assert orch.run_status_for(["completed", "failed"]) == "failed"
    assert orch.run_status_for(["completed", "ready"]) == "active"
    assert orch.run_status_for(["completed", "blocked"]) == "active"

    payload = orch.message_payload({"a": 1, "b": None, "c": "x"})
    assert payload == {"a": 1, "c": "x"}

    error = orch.OrchestrationError("CODE", "说明", status=400)
    assert error.code == "CODE" and error.message == "说明" and error.status == 400


# —— 存储（SQLite 状态迁移） ——


def test_tasks_deps_and_completion_unlock_dependents(store: OrchestrationStore) -> None:
    run = _run(store)
    assert run["status"] == "active" and run["session_id"] == "s1"
    # 同会话复用最近的 Run。
    assert store.ensure_run("s1", objective="其它")["id"] == run["id"]
    assert store.latest_run("s2") is None

    first = store.create_task(run["id"], "第一步", task_id="step1", title="第一步")
    assert first["status"] == "ready" and first["title"] == "第一步"
    second = store.create_task(run["id"], "第二步", task_id="step2", deps=["step1"])
    assert second["status"] == "pending" and second["deps"] == ["step1"]
    parallel = store.create_task(run["id"], "并行", task_id="step3")
    assert parallel["status"] == "ready"

    with pytest.raises(orch.OrchestrationError) as exists:
        store.create_task(run["id"], "重名", task_id="step1")
    assert exists.value.code == "TASK_EXISTS" and exists.value.status == 409
    with pytest.raises(orch.OrchestrationError) as invalid:
        store.create_task(run["id"], "坏 id", task_id="a.b")
    assert invalid.value.code == "INVALID_TASK_ID" and invalid.value.status == 400

    dispatch = _start(store, run["id"], "step1")
    assert dispatch["attempt"] == 1 and dispatch["mode"] == "readonly"
    assert dispatch["status"] == "dispatched" and dispatch["retry_of"] is None
    assert store.get_task("step1")["status"] == "dispatched"

    settled = store.settle_dispatch(
        dispatch["id"],
        report=orch.WorkerReport(outcome="succeeded", summary="完成一", files=("a.py",)),
    )
    assert settled["settled"] is True
    assert settled["task"]["status"] == "completed" and settled["task"]["result"] == "完成一"
    assert settled["dispatch"]["status"] == "completed"
    assert settled["dispatch"]["outcome"] == "succeeded"
    assert settled["dispatch"]["files_modified"] == ["a.py"]
    # 依赖自动解锁；Run 仍有未决任务 → active。
    assert store.get_task("step2")["status"] == "ready"
    assert store.latest_run("s1")["status"] == "active"

    for task_id in ("step2", "step3"):
        item = _start(store, run["id"], task_id)
        store.settle_dispatch(item["id"], report=orch.WorkerReport(outcome="succeeded"))
    assert store.latest_run("s1")["status"] == "completed"
    # 已结案的 Run 再次 ensure 会被重新激活。
    reactivated = store.ensure_run("s1", objective="下一轮")
    assert reactivated["id"] == run["id"] and reactivated["status"] == "active"
    assert store.latest_run("s1")["finished_at"] is None


def test_dispatch_attempts_retries_and_circuit_breaker(store: OrchestrationStore) -> None:
    run = _run(store)
    store.create_task(run["id"], "任务", task_id="t1")

    with pytest.raises(orch.OrchestrationError) as missing:
        _start(store, run["id"], "ghost")
    assert missing.value.code == "TASK_NOT_FOUND" and missing.value.status == 404

    first = _start(store, run["id"], "t1")
    with pytest.raises(orch.OrchestrationError) as busy:
        _start(store, run["id"], "t1")
    assert busy.value.code == "TASK_NOT_READY" and busy.value.status == 409

    failed = store.settle_dispatch(
        first["id"], report=orch.WorkerReport(outcome="failed", summary="第一次失败")
    )
    assert failed["dispatch"]["last_failure"] == orch.FAILURE_WORKER_FAILED
    assert failed["task"]["status"] == "ready" and failed["task"]["failure_count"] == 1

    second = _start(store, run["id"], "t1")
    assert second["attempt"] == 2 and second["retry_of"] == first["id"]
    # 正常结束但没交收尾块：同样计入失败。
    unreported = store.settle_dispatch(second["id"], report=None, turn_status="completed")
    assert unreported["dispatch"]["last_failure"] == orch.FAILURE_UNREPORTED
    assert unreported["task"]["failure_count"] == 2

    third = _start(store, run["id"], "t1")
    assert third["attempt"] == 3 and third["retry_of"] == second["id"]
    tripped = store.settle_dispatch(third["id"], report=None, turn_status="error", error="boom")
    assert tripped["dispatch"]["status"] == "failed"
    assert tripped["dispatch"]["last_failure"] == orch.FAILURE_ERROR
    assert tripped["task"]["status"] == "failed" and tripped["task"]["failure_count"] == 3
    assert store.latest_run("s1")["status"] == "failed"


def test_aborted_settlement_does_not_increment_failures(store: OrchestrationStore) -> None:
    run = _run(store)
    store.create_task(run["id"], "会被中断的任务", task_id="t1")
    dispatch = _start(store, run["id"], "t1")
    settled = store.settle_dispatch(dispatch["id"], report=None, turn_status="aborted")
    assert settled["dispatch"]["last_failure"] == orch.FAILURE_ABORTED
    assert settled["task"]["status"] == "ready" and settled["task"]["failure_count"] == 0


def test_settle_is_idempotent_and_rejects_unknown(store: OrchestrationStore) -> None:
    run = _run(store)
    store.create_task(run["id"], "任务", task_id="t1")
    dispatch = _start(store, run["id"], "t1")
    first = store.settle_dispatch(
        dispatch["id"],
        report=orch.WorkerReport(outcome="succeeded", summary="ok"),
        output_session="sub-1",
    )
    assert first["settled"] is True and first["dispatch"]["output_session"] == "sub-1"

    # 迟到/重复结算：不改状态、不重复投递邮件。
    again = store.settle_dispatch(
        dispatch["id"], report=None, turn_status="error", error="迟到汇报"
    )
    assert again["settled"] is False and again["reason"] == "already_settled"
    assert again["dispatch"]["status"] == "completed"
    assert again["task"]["status"] == "completed"
    messages = store.list_messages(run["id"])
    assert [item["type"] for item in messages] == ["dispatch", "worker_done"]
    worker_done = messages[-1]
    assert worker_done["payload"]["dispatch_id"] == dispatch["id"]
    assert worker_done["payload"]["task_id"] == "t1"
    assert worker_done["payload"]["awaiting_review"] is False

    with pytest.raises(orch.OrchestrationError) as unknown:
        store.settle_dispatch("dsp_missing", report=None)
    assert unknown.value.code == "DISPATCH_NOT_FOUND" and unknown.value.status == 404


def test_write_task_settles_for_review_and_review_decides(store: OrchestrationStore) -> None:
    run = _run(store)
    claimed = store.ensure_claimed_task(run["id"], "wt1", spec="改 README", title="改 README")
    assert claimed["status"] == "ready" and claimed["title"] == "改 README"

    dispatch = _start(store, run["id"], "wt1", mode="write", worktree="/tmp/wt")
    assert dispatch["mode"] == "write" and dispatch["worktree"] == "/tmp/wt"
    settled = store.settle_dispatch(
        dispatch["id"],
        report=orch.WorkerReport(outcome="succeeded", summary="改完了"),
        write_task=True,
    )
    # 写任务回合成功只完成 Dispatch；Task 回到 ready 等评审定稿。
    assert settled["dispatch"]["status"] == "completed"
    assert settled["task"]["status"] == "ready"
    assert settled["task"]["result"] == "改完了" and settled["task"]["completed_at"] is None
    review_msg = store.list_messages(run["id"])[-1]
    assert review_msg["type"] == "worker_done"
    assert review_msg["payload"]["awaiting_review"] is True

    approved = store.record_review("wt1", approved=True, note="可以")
    assert approved is not None
    assert approved["status"] == "completed" and approved["result"] == "可以"
    assert approved["completed_at"]
    assert store.latest_run("s1")["status"] == "completed"
    # 同结论重复提交幂等。
    repeated = store.record_review("wt1", approved=True, note="再点一次")
    assert repeated is not None and repeated["status"] == "completed"
    assert repeated["result"] == "可以"
    assert store.record_review("ghost", approved=True) is None

    store.ensure_claimed_task(run["id"], "wt2", spec="另一个", title="另一个")
    rejected = store.record_review("wt2", approved=False, note="不行")
    assert rejected is not None and rejected["status"] == "failed"
    assert rejected["result"] == "不行"
    assert store.latest_run("s1")["status"] == "failed"

    # 同一 id 重新领取：重置为 ready 并清零失败计数。
    reclaimed = store.ensure_claimed_task(run["id"], "wt1", spec="再来", title="再来")
    assert reclaimed["status"] == "ready"
    assert reclaimed["failure_count"] == 0 and reclaimed["result"] is None
    assert reclaimed["completed_at"] is None
    assert store.latest_run("s1")["status"] == "active"


def test_decision_gate_blocks_task_and_first_answer_wins(store: OrchestrationStore) -> None:
    run = _run(store)
    store.create_task(run["id"], "需要拍板", task_id="gate_task")
    dependent = store.create_task(run["id"], "后续", task_id="after", deps=["gate_task"])
    assert dependent["status"] == "pending"

    gate = store.create_gate(run["id"], "gate_task", question="是否继续？", options=["yes", "no"])
    assert gate["status"] == "pending" and gate["options"] == ["yes", "no"]
    assert store.get_task("gate_task")["status"] == "blocked"
    types = [item["type"] for item in store.list_messages(run["id"])]
    assert "decision_gate" in types

    with pytest.raises(orch.OrchestrationError) as busy:
        _start(store, run["id"], "gate_task")
    assert busy.value.code == "TASK_NOT_READY"
    with pytest.raises(orch.OrchestrationError) as second_gate:
        store.create_gate(run["id"], "gate_task", question="再来一个")
    assert second_gate.value.code == "TASK_BUSY"

    with pytest.raises(orch.OrchestrationError) as empty:
        store.resolve_gate(gate["id"], "   ")
    assert empty.value.code == "INVALID_RESOLUTION" and empty.value.status == 400

    resolved = store.resolve_gate(gate["id"], "yes")
    assert resolved["status"] == "resolved" and resolved["resolution"] == "yes"
    assert resolved["resolved_at"]
    assert store.get_task("gate_task")["status"] == "ready"
    assert store.get_task("after")["status"] == "pending"

    assert store.resolve_gate(gate["id"], "yes")["resolution"] == "yes"
    with pytest.raises(orch.OrchestrationError) as conflict:
        store.resolve_gate(gate["id"], "no")
    assert conflict.value.code == "ANSWER_CONFLICT" and conflict.value.status == 409
    with pytest.raises(orch.OrchestrationError) as missing:
        store.resolve_gate("gate_missing", "x")
    assert missing.value.code == "GATE_NOT_FOUND" and missing.value.status == 404


def test_reconcile_lost_and_run_view(tmp_path: Path) -> None:
    data = tmp_path / "data"
    first = OrchestrationStore(data)
    try:
        run = first.ensure_run("s1", objective="目标")
        first.create_task(run["id"], "在途", task_id="inflight")
        first.create_task(run["id"], "本进程仍在跑", task_id="activejob")
        d1 = _start(first, run["id"], "inflight", participant="cli:a")
        d2 = _start(first, run["id"], "activejob", participant="cli:b")
    finally:
        first.close()

    # 重新打开模拟重启：除仍在途集合外，其余 dispatched 判 lost 并落失败。
    second = OrchestrationStore(data)
    try:
        assert second.path.name == DB_FILE_NAME
        settled = second.reconcile_lost(active_dispatch_ids=[d2["id"]])
        assert [item["dispatch"]["id"] for item in settled] == [d1["id"]]
        assert second.get_dispatch(d1["id"])["last_failure"] == orch.FAILURE_LOST
        assert second.get_task("inflight")["status"] == "ready"
        assert second.get_task("inflight")["failure_count"] == 1
        assert second.get_dispatch(d2["id"])["status"] == "dispatched"
        assert second.get_task("activejob")["status"] == "dispatched"
        assert second.reconcile_lost(active_dispatch_ids=[d2["id"]]) == []

        view = second.run_view("s1")
        assert view["run"]["id"] == run["id"]
        tasks = {item["id"]: item for item in view["tasks"]}
        assert len(tasks["inflight"]["dispatches"]) == 1
        assert tasks["inflight"]["dispatches"][0]["status"] == "failed"
        assert tasks["inflight"]["dispatches"][0]["last_failure"] == orch.FAILURE_LOST
        assert tasks["activejob"]["status"] == "dispatched"
        assert view["gates"] == []
        assert [item["type"] for item in view["messages"]] == [
            "dispatch",
            "dispatch",
            "status",
        ]
        empty_view = second.run_view("no-such")
        assert empty_view["run"] is None
        assert empty_view["tasks"] == []
        assert empty_view["gates"] == []
        assert empty_view["messages"] == []
        assert empty_view["stats"]["tasks_total"] == 0
        assert empty_view["stats"]["dispatches_total"] == 0
    finally:
        second.close()


# —— P1：自动派发归属、退避重试、上报通道 ——


def test_iso_after_and_retry_due() -> None:
    assert orch.iso_after("2026-01-01T00:00:00+00:00", 5) == "2026-01-01T00:00:05+00:00"
    # 无法解析的时钟值退回原值，不阻塞结算。
    assert orch.iso_after("not-a-time", 5) == "not-a-time"
    assert orch.retry_due(None, "2026-01-01T00:00:00+00:00") is True
    assert orch.retry_due("", "2026-01-01T00:00:00+00:00") is True
    assert orch.retry_due("2026-01-01T00:00:05+00:00", "2026-01-01T00:00:04+00:00") is False
    assert orch.retry_due("2026-01-01T00:00:05+00:00", "2026-01-01T00:00:05+00:00") is True
    assert orch.retry_due("坏时间", "2026-01-01T00:00:00+00:00") is True


def test_due_tasks_assignee_and_retry_backoff(tmp_path: Path) -> None:
    ticks = ["2026-01-01T00:00:00+00:00"]

    def clock() -> str:
        return ticks[0]

    store = OrchestrationStore(tmp_path / "data", clock=clock, retry_delay=5.0)
    try:
        run = store.ensure_run("s1", objective="目标")
        store.create_task(run["id"], "手动任务", task_id="manual")
        store.create_task(run["id"], "自动任务", task_id="auto", assignee="cli:a")
        store.create_task(run["id"], "依赖任务", task_id="child", deps=["auto"], assignee="cli:b")
        assert [item["id"] for item in store.due_tasks()] == ["auto"]
        assert store.due_tasks()[0]["session_id"] == "s1"
        assert store.in_flight_count() == 0

        dispatch = _start(store, run["id"], "auto", participant="cli:a")
        assert store.in_flight_count() == 1
        assert store.due_tasks() == []

        # 失败回到 ready：指定了执行者的任务进入退避，到期前不再被监督器选中。
        store.settle_dispatch(dispatch["id"], report=None, turn_status="completed")
        task = store.get_task("auto")
        assert task["status"] == "ready" and task["failure_count"] == 1
        assert task["retry_at"] == "2026-01-01T00:00:05+00:00"
        assert store.in_flight_count() == 0
        assert store.due_tasks() == []
        ticks[0] = "2026-01-01T00:00:04+00:00"
        assert store.due_tasks() == []
        ticks[0] = "2026-01-01T00:00:05+00:00"
        assert [item["id"] for item in store.due_tasks()] == ["auto"]

        # 重派成功后完成，依赖任务自动就绪并被监督器选中（无退避）。
        again = _start(store, run["id"], "auto", participant="cli:a")
        assert again["attempt"] == 2 and again["retry_of"] == dispatch["id"]
        store.settle_dispatch(
            again["id"],
            report=orch.WorkerReport(outcome="succeeded", summary="好了"),
            turn_status="completed",
        )
        assert store.get_task("auto")["status"] == "completed"
        assert [item["id"] for item in store.due_tasks()] == ["child"]

        # 未绑定执行者的任务永远不会被自动派发。
        assert all(item["id"] != "manual" for item in store.due_tasks())
        assert store.get_task("manual")["status"] == "ready"
    finally:
        store.close()


def test_aborted_and_gate_ready_clear_retry_backoff(tmp_path: Path) -> None:
    store = OrchestrationStore(tmp_path / "data", retry_delay=0.0)
    try:
        run = store.ensure_run("s1", objective="目标")
        store.create_task(run["id"], "自动任务", task_id="auto", assignee="cli:a")
        dispatch = _start(store, run["id"], "auto", participant="cli:a")
        store.settle_dispatch(dispatch["id"], report=None, turn_status="aborted")
        task = store.get_task("auto")
        assert task["status"] == "ready" and task["failure_count"] == 0
        assert task["retry_at"] is not None

        gate = store.create_gate(run["id"], "auto", question="继续？", options=["yes"])
        assert store.get_task("auto")["status"] == "blocked"
        store.resolve_gate(gate["id"], "yes")
        task = store.get_task("auto")
        assert task["status"] == "ready" and task["retry_at"] is None
        assert [item["id"] for item in store.due_tasks()] == ["auto"]
    finally:
        store.close()


def test_submit_report_via_channel_and_token(tmp_path: Path) -> None:
    store = OrchestrationStore(tmp_path / "data")
    try:
        run = store.ensure_run("s1", objective="目标")
        store.create_task(run["id"], "任务", task_id="t1")
        dispatch = _start(store, run["id"], "t1", participant="cli:a")
        result = store.submit_report(
            dispatch["id"], orch.WorkerReport(outcome="succeeded", summary="通道上报")
        )
        assert result["settled"] is True
        assert result["dispatch"]["status"] == "completed"
        assert store.get_task("t1")["status"] == "completed"
        with pytest.raises(orch.OrchestrationError) as settled:
            store.submit_report(
                dispatch["id"], orch.WorkerReport(outcome="succeeded", summary="迟到")
            )
        assert settled.value.code == "DISPATCH_ALREADY_SETTLED" and settled.value.status == 409
        with pytest.raises(orch.OrchestrationError) as missing:
            store.submit_report("dsp_missing", orch.WorkerReport(outcome="succeeded"))
        assert missing.value.code == "DISPATCH_NOT_FOUND" and missing.value.status == 404

        # 写任务经通道上报成功：只完成 Dispatch，任务回 ready 等评审。
        store.create_task(run["id"], "写任务", task_id="w1", assignee="cli:a")
        write = store.start_dispatch(
            run["id"], "w1", session_id="s1", participant="cli:a", mode="write"
        )
        settled_write = store.submit_report(
            write["id"], orch.WorkerReport(outcome="succeeded", summary="改好了")
        )
        assert settled_write["dispatch"]["status"] == "completed"
        assert store.get_task("w1")["status"] == "ready"

        token = store.report_token()
        assert token and store.report_token() == token
    finally:
        store.close()

    reopened = OrchestrationStore(tmp_path / "data")
    try:
        assert reopened.report_token() == token
    finally:
        reopened.close()


# —— P2：看护（心跳/超时/失联）、用量统计、评审意见回灌 ——


def test_watchdog_dispatches_and_heartbeat(tmp_path: Path) -> None:
    ticks = ["2026-01-01T00:00:00+00:00"]

    def clock() -> str:
        return ticks[0]

    store = OrchestrationStore(tmp_path / "data", clock=clock)
    try:
        run = store.ensure_run("s1", objective="目标")
        store.create_task(run["id"], "任务", task_id="t1")
        dispatch = _start(store, run["id"], "t1", participant="cli:a")
        assert dispatch["last_heartbeat_at"] == ticks[0]
        assert dispatch["usage"] is None
        assert store.watchdog_dispatches() == []

        # 4 秒无推进：未到 5 秒阈值，不算无心跳。
        ticks[0] = "2026-01-01T00:00:04+00:00"
        assert store.watchdog_dispatches(timeout_s=3600.0, stall_s=5.0) == []

        # 6 秒无推进 → stalled；推进心跳后恢复。
        ticks[0] = "2026-01-01T00:00:06+00:00"
        flagged = store.watchdog_dispatches(timeout_s=3600.0, stall_s=5.0)
        assert [(item["id"], item["liveness"]) for item in flagged] == [
            (dispatch["id"], orch.LIVENESS_STALLED)
        ]
        assert store.touch_dispatch(dispatch["id"]) is True
        assert store.watchdog_dispatches(timeout_s=3600.0, stall_s=5.0) == []

        # 总时长超过时限 → timeout（优先于心跳判断）。
        ticks[0] = "2026-01-01T00:00:10+00:00"
        store.touch_dispatch(dispatch["id"])
        over = store.watchdog_dispatches(timeout_s=10.0, stall_s=100.0)
        assert [(item["id"], item["liveness"]) for item in over] == [
            (dispatch["id"], orch.LIVENESS_TIMEOUT)
        ]

        # 已结算的派发不再出现在看护扫描里，心跳更新也不命中。
        settled = store.settle_dispatch(dispatch["id"], report=None, turn_status="stalled")
        assert settled["dispatch"]["last_failure"] == orch.FAILURE_STALLED
        assert settled["task"]["status"] == "ready" and settled["task"]["failure_count"] == 1
        assert store.watchdog_dispatches(timeout_s=0.0, stall_s=0.0) == []
        assert store.touch_dispatch(dispatch["id"]) is False
        assert store.touch_dispatch("dsp_missing") is False
    finally:
        store.close()


def test_usage_and_run_view_stats(tmp_path: Path) -> None:
    ticks = ["2026-01-01T00:00:00+00:00"]

    def clock() -> str:
        return ticks[0]

    store = OrchestrationStore(tmp_path / "data", clock=clock)
    try:
        run = store.ensure_run("s1", objective="目标")
        store.create_task(run["id"], "任务", task_id="t1")
        d1 = _start(store, run["id"], "t1", participant="cli:a")
        ticks[0] = "2026-01-01T00:00:02+00:00"
        store.settle_dispatch(
            d1["id"],
            report=orch.WorkerReport(outcome="succeeded", summary="ok", files=("a.py",)),
            usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )
        store.create_task(run["id"], "二", task_id="t2")
        d2 = _start(store, run["id"], "t2", participant="cli:b")
        ticks[0] = "2026-01-01T00:00:05+00:00"
        store.settle_dispatch(
            d2["id"],
            report=None,
            turn_status="error",
            error="boom",
            usage={"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
        )
        view = store.run_view("s1")
        stats = view["stats"]
        assert stats["tasks_total"] == 2
        assert stats["tasks_by_status"] == {"completed": 1, "ready": 1}
        assert stats["dispatches_total"] == 2
        assert stats["dispatches_failed"] == 1
        assert stats["files_changed"] == ["a.py"]
        assert stats["duration_seconds"] == 5.0
        assert stats["tokens"] == {"input_tokens": 13, "output_tokens": 6, "total_tokens": 19}

        by_id = {item["id"]: item for item in view["tasks"]}
        assert by_id["t1"]["stats"]["dispatches_total"] == 1
        assert by_id["t1"]["stats"]["files_modified"] == ["a.py"]
        assert by_id["t1"]["stats"]["tokens"]["total_tokens"] == 15
        assert by_id["t1"]["dispatches"][0]["usage"]["total_tokens"] == 15
        assert by_id["t2"]["stats"]["dispatches_failed"] == 1
        assert by_id["t2"]["stats"]["duration_seconds"] == 3.0
    finally:
        store.close()


def test_review_note_feedback_to_worker(store: OrchestrationStore) -> None:
    run = _run(store)
    store.ensure_claimed_task(run["id"], "w1", spec="改", title="改")
    dispatch = _start(store, run["id"], "w1", participant="cli:a", mode="write", worktree="/w")
    store.settle_dispatch(
        dispatch["id"],
        report=orch.WorkerReport(outcome="succeeded", summary="ok"),
        write_task=True,
    )
    rejected = store.record_review("w1", approved=False, note="请补测试")
    assert rejected is not None
    assert rejected["status"] == "failed" and rejected["review_note"] == "请补测试"
    worker_msgs = [
        item
        for item in store.list_messages(run["id"])
        if item["to"] == "cli:a" and item["subject"] == "review: rejected"
    ]
    assert len(worker_msgs) == 1
    assert worker_msgs[0]["body"] == "请补测试"
    assert worker_msgs[0]["payload"]["note"] == "请补测试"
    assert worker_msgs[0]["payload"]["approved"] is False

    # 无备注的评审不产生 worker 邮件；重新领取后保留上轮评审意见（回灌给下次写派发）。
    assert store.record_review("w1", approved=False, note=None) is not None
    reclaimed = store.ensure_claimed_task(run["id"], "w1", spec="改", title="改")
    assert reclaimed["status"] == "ready"
    assert reclaimed["review_note"] == "请补测试"


def test_send_message_records_inbox_defaults_and_validates(tmp_path: Path) -> None:
    store = OrchestrationStore(tmp_path / "data")
    try:
        # 无 Run 时自动建 Run；收件人留空=整个运行、发件人留空=coordinator；不改任务状态。
        created = store.send_message("s1", subject="  开工  ", body="先读代码")
        run = store.latest_run("s1")
        assert run is not None and run["objective"] == "开工"
        assert created["id"].startswith("msg_")
        assert (created["subject"], created["body"], created["type"]) == (
            "开工",
            "先读代码",
            "status",
        )
        assert created["to"] == f"run:{run['id']}"
        assert created["from"] == run["coordinator"]
        assert created["read"] is False and created["payload"] is None
        assert [item["id"] for item in store.run_view("s1")["messages"]] == [created["id"]]

        explicit = store.send_message(
            "s1",
            subject="继续？",
            body="等你拍板",
            to_addr=" cli:codex ",
            message_type="question",
            from_addr="coordinator",
        )
        assert (explicit["to"], explicit["from"], explicit["type"]) == (
            "cli:codex",
            "coordinator",
            "question",
        )
        assert store.latest_run("s1")["id"] == run["id"]
        assert [item["id"] for item in store.list_messages(run["id"])] == [
            created["id"],
            explicit["id"],
        ]

        with pytest.raises(orch.OrchestrationError) as blank:
            store.send_message("s1", subject="   ")
        assert blank.value.code == "INVALID_MESSAGE" and blank.value.status == 400
        with pytest.raises(orch.OrchestrationError) as bad_type:
            store.send_message("s1", subject="x", message_type="bogus")
        assert bad_type.value.code == "INVALID_MESSAGE_TYPE" and bad_type.value.status == 400
    finally:
        store.close()


def test_v1_database_migrates_to_v2(tmp_path: Path) -> None:
    import sqlite3

    from universal_agent.orchestration.store import _SCHEMA_V1

    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data / DB_FILE_NAME)
    conn.executescript(_SCHEMA_V1)
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()

    store = OrchestrationStore(data)
    try:
        run = store.ensure_run("s1", objective="目标")
        store.create_task(run["id"], "老库新列", task_id="t1", assignee="cli:a")
        task = store.get_task("t1")
        assert task["assignee"] == "cli:a" and task["retry_at"] is None
        assert task["review_note"] is None
        assert [item["id"] for item in store.due_tasks()] == ["t1"]
        dispatch = _start(store, run["id"], "t1", participant="cli:a")
        assert dispatch["last_heartbeat_at"] and dispatch["usage"] is None
        assert store.touch_dispatch(dispatch["id"]) is True
        # 迁移到 v4：老库可直接使用提问表与 waiting 状态。
        asked = store.ask_question(dispatch["id"], "老库也能提问吗？")
        assert asked["status"] == "pending"
        assert asked["message_id"] and asked["message_id"].startswith("msg_")
        assert store.get_dispatch(dispatch["id"])["status"] == "waiting"
        # 迁移到 v5：老库也可用 reply_to 与逐读者收件箱。
        notice = next(m for m in store.list_messages(run["id"]) if m["type"] == "dispatch")
        sent = store.send_message(
            "s1", subject="老库消息", to_addr=f"dispatch:{dispatch['id']}", from_addr="user"
        )
        assert sent["reply_to"] is None
        assert [
            item["id"]
            for item in store.inbox(
                run["id"],
                f"dispatch:{dispatch['id']}",
                participant="cli:a",
                dispatch_id=dispatch["id"],
            )
        ] == [notice["id"], sent["id"]]
    finally:
        store.close()


# —— ask：worker 中途提问与答复唤醒 ——


def test_parse_and_split_worker_question() -> None:
    text = (
        "先确认一下\n===WORKER_QUESTION===\nquestion: 选 A 还是 B？\noptions: A, B / C\n===END==="
    )
    visible, question = orch.split_worker_question(text)
    assert visible == "先确认一下"
    assert question == orch.WorkerQuestion(question="选 A 还是 B？", options=("A", "B", "C"))
    assert orch.parse_worker_question(text) == question

    # 中文冒号、无选项；无 question 键时裸行即问题。
    chinese = "===WORKER_QUESTION===\nquestion：用哪个端口？\n===END==="
    parsed = orch.parse_worker_question(chinese)
    assert parsed is not None and parsed.question == "用哪个端口？" and parsed.options == ()
    bare = "===WORKER_QUESTION===\n要发布吗？\n===END==="
    assert orch.parse_worker_question(bare) == orch.WorkerQuestion(question="要发布吗？")

    # 空问题 / 缺标记：不剥离原文。
    empty = "正文\n===WORKER_QUESTION===\noptions: A, B\n===END==="
    assert orch.parse_worker_question(empty) is None
    assert orch.split_worker_question(empty) == (empty, None)
    assert orch.split_worker_question("没有提问块") == ("没有提问块", None)


def test_ask_question_answer_and_wakeup_state(tmp_path: Path) -> None:
    store = OrchestrationStore(tmp_path / "data")
    try:
        run = store.ensure_run("s1", objective="提问闭环")
        store.create_task(run["id"], "调研", task_id="t1")
        dispatch = _start(store, run["id"], "t1", participant="cli:a")

        asked = store.ask_question(
            dispatch["id"],
            "  要跑全量测试吗？  ",
            options=["是", "否", "是", " "],
            asked_by="cli:a",
        )
        assert asked["id"].startswith("q_")
        assert asked["status"] == "pending" and asked["answer"] is None
        assert asked["question"] == "要跑全量测试吗？" and asked["options"] == ["是", "否"]
        assert asked["dispatch_id"] == dispatch["id"] and asked["task_id"] == "t1"
        assert store.get_dispatch(dispatch["id"])["status"] == "waiting"
        question_messages = [m for m in store.list_messages(run["id"]) if m["type"] == "question"]
        assert len(question_messages) == 1
        assert question_messages[0]["from"] == "cli:a"
        assert question_messages[0]["to"] == run["coordinator"]
        assert question_messages[0]["payload"]["question_id"] == asked["id"]
        # 等待答复的派发不参与看护/失联/并发计数，也不会被重启对账记为 lost。
        assert store.watchdog_dispatches() == []
        assert store.orphan_dispatches(active_ids=[], grace_s=0) == []
        assert store.in_flight_count() == 0
        assert store.reconcile_lost() == []
        assert store.latest_question_for_dispatch(dispatch["id"])["status"] == "pending"
        assert store.resumable_dispatches() == []
        assert [q["id"] for q in store.run_view("s1")["questions"]] == [asked["id"]]

        answered = store.answer_question(asked["id"], "  跑全量  ", answered_by="user")
        assert answered["question"]["status"] == "answered"
        assert answered["question"]["answer"] == "跑全量"
        assert answered["question"]["answered_by"] == "user"
        assert answered["question"]["answered_at"]
        assert answered["dispatch"]["status"] == "waiting"
        answer_messages = [
            m
            for m in store.list_messages(run["id"])
            if m["payload"]
            and m["payload"].get("question_id") == asked["id"]
            and m["type"] == "status"
        ]
        assert len(answer_messages) == 1
        assert answer_messages[0]["to"] == "cli:a" and answer_messages[0]["body"] == "跑全量"
        assert [d["id"] for d in store.resumable_dispatches()] == [dispatch["id"]]

        # 幂等：同答案重复提交不重复投递；不同答案冲突。
        again = store.answer_question(asked["id"], "跑全量")
        assert again["question"]["answered_at"] == answered["question"]["answered_at"]
        assert (
            len(
                [
                    m
                    for m in store.list_messages(run["id"])
                    if m["payload"] and m["payload"].get("question_id") == asked["id"]
                ]
            )
            == 2
        )
        with pytest.raises(orch.OrchestrationError) as conflict:
            store.answer_question(asked["id"], "只跑单测")
        assert conflict.value.code == "ANSWER_CONFLICT" and conflict.value.status == 409

        # 再次提问：派发仍 waiting 可提问；最新提问为 pending 时不可唤醒。
        second = store.ask_question(dispatch["id"], "那 CI 呢？", options=("跑", "不跑"))
        assert second["status"] == "pending"
        assert store.resumable_dispatches() == []
        assert store.latest_question_for_dispatch(dispatch["id"])["id"] == second["id"]

        # 答复后即可唤醒；续跑结束直接用收尾块结算 waiting 派发，未决提问随结算作废。
        store.answer_question(second["id"], "跑")
        assert [d["id"] for d in store.resumable_dispatches()] == [dispatch["id"]]
        third = store.ask_question(dispatch["id"], "最后一个问题")
        settled = store.settle_dispatch(
            dispatch["id"],
            report=orch.WorkerReport(outcome="succeeded", summary="做完了"),
            turn_status="completed",
        )
        assert settled["settled"] is True and settled["dispatch"]["status"] == "completed"
        assert store.get_question(second["id"])["status"] == "answered"
        assert store.get_question(third["id"])["status"] == "expired"
        with pytest.raises(orch.OrchestrationError) as expired:
            store.answer_question(third["id"], "晚了")
        assert expired.value.code == "QUESTION_EXPIRED" and expired.value.status == 409
        with pytest.raises(orch.OrchestrationError) as inactive:
            store.ask_question(dispatch["id"], "还能问吗")
        assert inactive.value.code == "DISPATCH_NOT_ACTIVE" and inactive.value.status == 409

        # 校验：空问题 / 空答复 / 未知派发 / 未知提问。
        with pytest.raises(orch.OrchestrationError) as blank_question:
            store.ask_question(dispatch["id"], "   ")
        assert (
            blank_question.value.code == "INVALID_QUESTION" and blank_question.value.status == 400
        )
        with pytest.raises(orch.OrchestrationError) as unknown_dispatch:
            store.ask_question("dsp_nope", "x")
        assert unknown_dispatch.value.code == "DISPATCH_NOT_FOUND"
        assert unknown_dispatch.value.status == 404
        with pytest.raises(orch.OrchestrationError) as blank_answer:
            store.answer_question(asked["id"], "   ")
        assert blank_answer.value.code == "INVALID_ANSWER" and blank_answer.value.status == 400
        with pytest.raises(orch.OrchestrationError) as unknown_question:
            store.answer_question("q_nope", "x")
        assert unknown_question.value.code == "QUESTION_NOT_FOUND"
        assert unknown_question.value.status == 404
        assert store.list_questions(run["id"], status="pending") == []
        assert len(store.list_questions(run["id"], status="expired")) == 1
    finally:
        store.close()


# —— 消息投递语义：地址解析 / 收件箱匹配 / 已读与 ack / reply_to ——


def test_parse_message_address_and_reach_rules() -> None:
    assert orch.parse_message_address("", run_id="run_1").canonical == "run:run_1"
    assert orch.parse_message_address("  ").canonical == ""
    all_addr = orch.parse_message_address("@ALL")
    assert (all_addr.kind, all_addr.canonical) == ("all", "@all")
    run_addr = orch.parse_message_address("run:run_9")
    assert (run_addr.kind, run_addr.value, run_addr.canonical) == ("run", "run_9", "run:run_9")
    dsp_addr = orch.parse_message_address("dispatch:dsp_7")
    assert (dsp_addr.kind, dsp_addr.canonical) == ("dispatch", "dispatch:dsp_7")
    ref = orch.parse_message_address("@codex")
    assert (ref.kind, ref.value) == ("participant", "codex")
    user_ref = orch.parse_message_address("user")
    assert (user_ref.kind, user_ref.value) == ("participant", "user")
    with pytest.raises(orch.OrchestrationError) as missing_run:
        orch.parse_message_address("run:")
    assert missing_run.value.code == "INVALID_ADDRESS" and missing_run.value.status == 400
    with pytest.raises(orch.OrchestrationError) as missing_dispatch:
        orch.parse_message_address("dispatch: ")
    assert missing_dispatch.value.code == "INVALID_ADDRESS"
    assert orch.is_coordinator_address(" User ", "user")
    assert orch.is_coordinator_address("coordinator", "user")
    assert not orch.is_coordinator_address("cli:a", "user")

    def reaches(message: dict[str, str], **overrides: Any) -> bool:
        params: dict[str, Any] = {
            "reader": "dispatch:dsp_1",
            "run_id": "run_1",
            "coordinator": "user",
            "participant": "cli:a",
            "dispatch_id": "dsp_1",
        }
        params.update(overrides)
        return orch.message_reaches(message, **params)

    assert reaches({"from": "user", "to": "dispatch:dsp_1"})
    assert not reaches({"from": "user", "to": "dispatch:dsp_2"})
    assert reaches({"from": "user", "to": "run:run_1"})
    assert reaches({"from": "user", "to": "@all"})
    assert not reaches({"from": "user", "to": "run:other"})
    assert reaches({"from": "user", "to": "cli:a"})
    assert reaches({"from": "user", "to": "@cli:a"})
    assert reaches({"from": "user", "to": "aliased-name"}, aliases=["aliased-name"])
    # 自己发的消息不回显（按参与者 id 或派发地址）。
    assert not reaches({"from": "cli:a", "to": "run:run_1"})
    assert not reaches({"from": "dispatch:dsp_1", "to": "@all"})
    # 协调者收件箱：收到 run/@all/协调者地址与 worker 的消息，自己发的不回显。
    coord = {"reader": "user", "participant": None, "dispatch_id": None}
    assert reaches({"from": "cli:a", "to": "user"}, **coord)
    assert reaches({"from": "cli:a", "to": "coordinator"}, **coord)
    assert reaches({"from": "cli:a", "to": "@all"}, **coord)
    assert not reaches({"from": "user", "to": "run:run_1"}, **coord)
    assert not reaches({"from": "cli:a", "to": "cli:b"}, **coord)
    # 空地址按运行广播兼容旧数据。
    assert reaches({"from": "user", "to": ""})


def test_message_reply_to_inbox_receipts_and_ack(tmp_path: Path) -> None:
    store = OrchestrationStore(tmp_path / "data")
    try:
        run = store.ensure_run("s1", objective="消息投递")
        store.create_task(run["id"], "任务A", task_id="t1")
        store.create_task(run["id"], "任务B", task_id="t2")
        d1 = _start(store, run["id"], "t1", participant="cli:a")
        d2 = _start(store, run["id"], "t2", participant="cli:b")
        # 派发登记时会写一条 `dispatch` 通知到参与者邮箱：先让两个派发读者各自读掉。
        notices = [m for m in store.list_messages(run["id"]) if m["type"] == "dispatch"]
        notice_a = next(m for m in notices if m["to"] == "cli:a")
        notice_b = next(m for m in notices if m["to"] == "cli:b")
        for dispatch_row in (d1, d2):
            store.inbox(
                run["id"],
                f"dispatch:{dispatch_row['id']}",
                participant=str(dispatch_row["participant"]),
                dispatch_id=str(dispatch_row["id"]),
            )

        with pytest.raises(orch.OrchestrationError) as bad_reply:
            store.send_message("s1", subject="x", reply_to="msg_nope")
        assert bad_reply.value.code == "MESSAGE_NOT_FOUND" and bad_reply.value.status == 404

        root = store.send_message(
            "s1", subject="总纲", body="都看一下", to_addr=f"run:{run['id']}", from_addr="user"
        )
        direct = store.send_message(
            "s1",
            subject="给 A",
            body="你先改",
            to_addr=f"dispatch:{d1['id']}",
            from_addr="user",
            reply_to=root["id"],
        )
        assert direct["reply_to"] == root["id"]
        other = store.send_message("s1", subject="给 B", body="你看另一个", to_addr="cli:b")
        ask_msg = store.send_message("s1", subject="问 A", body="选哪个？", to_addr="cli:a")

        # A 的派发收件箱：run 广播 + 直投该派发 + 发给该参与者的消息；不含发给别人的与自己的发言。
        inbox_a = store.inbox(
            run["id"], f"dispatch:{d1['id']}", participant="cli:a", dispatch_id=d1["id"]
        )
        assert [m["id"] for m in inbox_a] == [root["id"], direct["id"], ask_msg["id"]]
        assert (
            store.inbox(
                run["id"], f"dispatch:{d1['id']}", participant="cli:a", dispatch_id=d1["id"]
            )
            == []
        )
        assert store.get_message(direct["id"])["read"] is True

        # 逐读者回执：A 读过不影响 B（参与者读者仍未读过派发通知）；B 收件箱看到广播与点名的。
        inbox_b = store.inbox(run["id"], "cli:b", participant="cli:b")
        assert [m["id"] for m in inbox_b] == [notice_b["id"], root["id"], other["id"]]
        assert notice_b["id"] != notice_a["id"]
        assert {item["reader"] for item in store.message_receipts(root["id"])} == {
            "cli:b",
            f"dispatch:{d1['id']}",
        }
        # 回执按读者隔离：B 的参与者读者读过后，B 的派发读者仍能看到广播与点名的 `other`。
        d2_left = store.inbox(
            run["id"], f"dispatch:{d2['id']}", participant="cli:b", dispatch_id=d2["id"]
        )
        assert [m["id"] for m in d2_left] == [root["id"], other["id"]]

        # peek：返回未读但不落回执、不标记已读；ack 幂等保留首次确认时间。
        peek_msg = store.send_message(
            "s1", subject="peek", to_addr=f"dispatch:{d2['id']}", from_addr="user"
        )
        peeked = store.inbox(
            run["id"],
            f"dispatch:{d2['id']}",
            participant="cli:b",
            dispatch_id=d2["id"],
            mark_read=False,
        )
        assert [m["id"] for m in peeked] == [peek_msg["id"]]
        assert store.get_message(peek_msg["id"])["read"] is False
        acked = store.mark_message_read(peek_msg["id"], f"dispatch:{d2['id']}", ack=True)
        assert acked["read"] is True
        first_receipt = store.message_receipts(peek_msg["id"])[0]
        assert first_receipt["acked_at"] and first_receipt["read_at"]
        again = store.mark_message_read(peek_msg["id"], f"dispatch:{d2['id']}", ack=True)
        assert again["read"] is True
        assert store.message_receipts(peek_msg["id"])[0]["acked_at"] == first_receipt["acked_at"]
        # 确认过的消息已读，再次读收件箱不再返回。
        assert (
            store.inbox(
                run["id"], f"dispatch:{d2['id']}", participant="cli:b", dispatch_id=d2["id"]
            )
            == []
        )

        # 自己发的消息不回显：A 给 run 广播，A 自己的派发收件箱看不到。
        own = store.send_message(
            "s1", subject="我来汇报", to_addr=f"run:{run['id']}", from_addr="cli:a"
        )
        a_again = store.inbox(
            run["id"], f"dispatch:{d1['id']}", participant="cli:a", dispatch_id=d1["id"]
        )
        assert own["id"] not in [m["id"] for m in a_again]
        assert a_again == []

        # 协调者收件箱（user）：只收到 worker 发来的（run 广播/点名），自己发的不回显。
        coord_inbox = store.inbox(run["id"], "user")
        assert [m["id"] for m in coord_inbox] == [own["id"]]
        assert store.inbox(run["id"], "user") == []
        # 显式空地址在读者身份之外仍可按运行广播投递。
        late = store.send_message(
            "s1", subject="再广播", to_addr=f"run:{run['id']}", from_addr="cli:b"
        )
        assert [m["id"] for m in store.inbox(run["id"], "user")] == [late["id"]]

        with pytest.raises(orch.OrchestrationError) as unknown_msg:
            store.mark_message_read("msg_nope", "user")
        assert unknown_msg.value.code == "MESSAGE_NOT_FOUND" and unknown_msg.value.status == 404
        with pytest.raises(orch.OrchestrationError) as blank_reader:
            store.inbox(run["id"], "   ")
        assert blank_reader.value.code == "INVALID_READER" and blank_reader.value.status == 400
    finally:
        store.close()


def test_question_answer_reply_to_and_dispatch_inbox(tmp_path: Path) -> None:
    store = OrchestrationStore(tmp_path / "data")
    try:
        run = store.ensure_run("s1", objective="提问邮件联动")
        store.create_task(run["id"], "任务", task_id="t1")
        dispatch = _start(store, run["id"], "t1", participant="cli:a")
        # 先让该派发读掉派发通知，收件箱里剩下的才是后续投递。
        store.inbox(
            run["id"],
            f"dispatch:{dispatch['id']}",
            participant="cli:a",
            dispatch_id=dispatch["id"],
        )
        asked = store.ask_question(dispatch["id"], "用哪个方案？", options=("A", "B"))
        question_msg_id = asked["message_id"]
        assert isinstance(question_msg_id, str) and question_msg_id.startswith("msg_")
        question_msg = store.get_message(question_msg_id)
        assert question_msg is not None and question_msg["type"] == "question"
        assert question_msg["payload"]["question_id"] == asked["id"]
        # 协调者收件箱能看到提问邮件。
        assert [m["id"] for m in store.inbox(run["id"], "user")] == [question_msg_id]

        answered = store.answer_question(asked["id"], "方案A", answered_by="user")
        answer_msg = answered["message"]
        assert answer_msg is not None and answer_msg["reply_to"] == question_msg_id
        assert answer_msg["body"] == "方案A"
        assert answer_msg["payload"]["question_id"] == asked["id"]
        # 等待派发的收件箱收到答复邮件；同答案重复提交返回同一答复邮件。
        inbox = store.inbox(
            run["id"],
            f"dispatch:{dispatch['id']}",
            participant="cli:a",
            dispatch_id=dispatch["id"],
        )
        assert [m["id"] for m in inbox] == [answer_msg["id"]]
        again = store.answer_question(asked["id"], "方案A")
        assert again["message"] is not None and again["message"]["id"] == answer_msg["id"]
    finally:
        store.close()
