"""多智能体编排任务层（P0）单测：完成协议纯逻辑 + SQLite 状态迁移。"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from universal_agent.agenthub import orchestration as orch
from universal_agent.agenthub.orchestration_store import DB_FILE_NAME, OrchestrationStore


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
        assert second.run_view("no-such") == {
            "run": None,
            "tasks": [],
            "gates": [],
            "messages": [],
        }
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


def test_v1_database_migrates_to_v2(tmp_path: Path) -> None:
    import sqlite3

    from universal_agent.agenthub.orchestration_store import _SCHEMA_V1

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
        assert [item["id"] for item in store.due_tasks()] == ["t1"]
    finally:
        store.close()
