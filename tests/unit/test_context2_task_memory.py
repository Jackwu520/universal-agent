"""Context 2.0 任务工作记忆契约测试。

覆盖任务书里最容易悄悄坏掉的几条：
1. 权威性分层——模型笔记不能改写/撤销用户约束、Goal 与程序核验；
2. 版本与历史——替代保留旧版本，冲突双方都保留并标注；
3. 证据校验——只接受真实存在的 seq:/path:/R 引用，不凭空造地址；
4. 任务边界——A→B 切换归档旧消息、旧任务记录不注入新任务，终态释放正文且重启不复活；
5. 折叠幂等——重复事件/损坏事件不放大成崩溃，重新折叠结果一致。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from universal_agent.agent.context.session.events import (
    SessionEventType,
    TaskLifecycleData,
    TaskMemoryData,
)
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.context.session.task_memory import (
    TaskMemoryError,
    TaskMemoryService,
    TaskRecord,
    fold_task_state,
)
from universal_agent.agent.intelligence.contracts.types import (
    AssistantMessage,
    TextBlock,
    ToolResultMessage,
)
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id

START = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


async def _setup(tmp_path):
    clock = FrozenClock(start=START)
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(store, clock, session_id=new_session_id(), cwd=str(tmp_path))
    svc = TaskMemoryService(log, clock=clock)
    return log, svc, clock, store


def _goal(
    *,
    gid: str = "g1",
    objective: str = "补上退款汇总并交付",
    revision: int = 1,
    phase: str = "active",
    conditions: list[object] | None = None,
    verification_state: str = "pending",
    detail: str = "",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=gid,
        objective=objective,
        revision=revision,
        phase=phase,
        acceptance=SimpleNamespace(conditions=conditions or [], version=1),
        verification=SimpleNamespace(state=verification_state, detail=detail),
    )


async def test_lightweight_task_constraints_and_authority(tmp_path) -> None:
    log, svc, clock, _ = await _setup(tmp_path)
    text = "金额使用整数分。所有产出必须写到 artifacts/final_delivery.md。"
    user_event = log.user_message(text)
    boundary = svc.begin_turn(turn=1, user_seq=user_event.seq, user_text=text, goal=None)
    assert boundary.task_id == f"lt-{user_event.seq}"
    assert boundary.started is True and boundary.changed is False

    constraints = svc.register_user_constraints(text, user_seq=user_event.seq, turn=1)
    assert len(constraints) == 2
    assert all(r.author == "user" and r.verified and r.kind == "constraint" for r in constraints)
    assert constraints[0].source.type == "user_message"
    assert constraints[0].source.seq == user_event.seq
    # 重复登记同一句用户原文不产生新记录（去重）。
    assert svc.register_user_constraints(text, user_seq=user_event.seq, turn=2) == []

    # 模型不能写 constraint / goal / evidence 等权威类别。
    with pytest.raises(TaskMemoryError):
        svc.note(action="put", kind="constraint", text="改为浮点金额", turn=1)
    # 模型不能替代或撤销权威记录。
    with pytest.raises(TaskMemoryError):
        svc.note(
            action="supersede",
            kind="decision",
            text="改用浮点",
            supersedes=[constraints[0].id],
            turn=1,
        )
    with pytest.raises(TaskMemoryError):
        svc.note(action="retire", record_id=constraints[0].id, turn=1)

    n1 = svc.note(action="put", kind="decision", text="退款记录使用 SQLite", turn=1)
    assert n1.author == "model" and n1.verified is False
    assert n1.source.type == "model_note" and n1.version == 1
    n2 = svc.note(
        action="supersede",
        kind="decision",
        text="退款记录改用 JSON Lines",
        supersedes=[n1.id],
        turn=2,
    )
    assert n2.version == 2 and n2.supersedes == [n1.id]
    snap = svc.snapshot
    old = snap.records[n1.id]
    assert old.status == "superseded" and old.superseded_by == n2.id
    assert old.version == 1  # 旧版本保留，历史仍可回查
    assert snap.records[n2.id].status == "active"
    assert clock.now() == START


async def test_conflict_keeps_both_sides_and_evidence_is_validated(tmp_path) -> None:
    log, svc, _clock, _ = await _setup(tmp_path)
    user_event = log.user_message("必须保留已验收产物。")
    svc.begin_turn(turn=1, user_seq=user_event.seq, user_text="必须保留已验收产物。", goal=None)
    svc.register_user_constraints("必须保留已验收产物。", user_seq=user_event.seq, turn=1)

    a = svc.note(action="put", kind="fact", text="构建目录在 build/", turn=1)
    with pytest.raises(TaskMemoryError):
        svc.note(action="put", kind="fact", text="无来源", evidence=["http://example.com"], turn=1)
    with pytest.raises(TaskMemoryError):
        svc.note(action="put", kind="fact", text="无来源", evidence=["seq:99999"], turn=1)
    with pytest.raises(TaskMemoryError):
        svc.note(action="put", kind="fact", text="无来源", evidence=["R9999"], turn=1)
    # 路径证据只接受工作区内相对路径，拒绝绝对路径/盘符/上跳。
    with pytest.raises(TaskMemoryError):
        svc.note(action="put", kind="fact", text="无来源", evidence=["path:/etc/passwd"], turn=1)
    with pytest.raises(TaskMemoryError):
        svc.note(action="put", kind="fact", text="无来源", evidence=["path:../secret.txt"], turn=1)
    with pytest.raises(TaskMemoryError):
        svc.note(action="put", kind="fact", text="无来源", evidence=["path:C:\\secret.txt"], turn=1)
    ok = svc.note(
        action="put", kind="fact", text="产物在工作区内", evidence=["path:artifacts/out.md"], turn=1
    )
    assert ok.evidence == ["path:artifacts/out.md"]
    with pytest.raises(TaskMemoryError):
        svc.note(action="put", kind="fact", text="依赖不存在", depends_on=["R9999"], turn=1)

    b = svc.note(
        action="conflict",
        kind="fact",
        text="构建目录在 dist/",
        conflicts_with=[a.id],
        evidence=[f"seq:{user_event.seq}"],
        turn=1,
    )
    snap = svc.snapshot
    assert snap.records[a.id].current and snap.records[b.id].current
    assert snap.records[b.id].conflicts_with == [a.id]
    assert snap.records[b.id].evidence == [f"seq:{user_event.seq}"]
    with pytest.raises(TaskMemoryError):
        svc.note(action="conflict", kind="fact", text="缺少目标", turn=1)


async def test_tool_results_register_failure_artifact_and_verified_evidence(tmp_path) -> None:
    _log, svc, _clock, _ = await _setup(tmp_path)
    user_event = _log.user_message("修复失败测试并交付。")
    svc.begin_turn(turn=1, user_seq=user_event.seq, user_text="修复失败测试并交付。", goal=None)

    # 失败工具结果 → failure 记录，带来源与事件定位。
    failed = _log.tool_result(
        ToolResultMessage(
            tool_call_id="c1", content=[TextBlock(text="AssertionError: boom")], is_error=True
        ),
        code="TOOL_FAILED",
    )
    rec = svc.register_tool_result(
        tool="shell",
        tool_call_id="c1",
        seq=failed.seq,
        is_error=True,
        code="TOOL_FAILED",
        content="AssertionError: boom",
        arguments={"command": "pytest"},
        turn=1,
        step=2,
    )
    assert rec is not None and rec.kind == "failure" and rec.author == "program"
    assert rec.source.seq == failed.seq and "TOOL_FAILED" in rec.text
    assert rec.verified is False  # 模型/程序写的失败记录不是完成证据

    # 写文件成功 → artifact 记录 + path: 证据。
    wrote = _log.tool_result(
        ToolResultMessage(tool_call_id="c2", content=[TextBlock(text="ok")], is_error=False)
    )
    artifact = svc.register_tool_result(
        tool="write_file",
        tool_call_id="c2",
        seq=wrote.seq,
        is_error=False,
        code=None,
        content="ok",
        arguments={"path": "artifacts/final_delivery.md"},
        turn=1,
        step=3,
    )
    assert artifact is not None and artifact.kind == "artifact"
    assert artifact.evidence == ["path:artifacts/final_delivery.md"] and artifact.verified is True

    # shell 跑测试成功 → 程序核验 evidence（带 seq: 定位）。
    ran = _log.tool_result(
        ToolResultMessage(tool_call_id="c3", content=[TextBlock(text="12 passed")], is_error=False)
    )
    evidence = svc.register_tool_result(
        tool="shell",
        tool_call_id="c3",
        seq=ran.seq,
        is_error=False,
        code=None,
        content="12 passed\n",
        arguments={"command": "python -m pytest -q"},
        turn=1,
        step=4,
    )
    assert evidence is not None and evidence.kind == "evidence" and evidence.verified is True
    assert evidence.evidence == [f"seq:{ran.seq}"]
    # 无任务归属时不登记（不混入其他任务）。
    svc.finish("cancel", reason="test_done", turn=1)
    assert (
        svc.register_tool_result(
            tool="shell",
            tool_call_id="c4",
            seq=ran.seq,
            is_error=False,
            code=None,
            content="ok",
            arguments={"command": "pytest"},
            turn=2,
            step=1,
        )
        is None
    )


async def test_goal_bind_sync_and_authority_records(tmp_path) -> None:
    log, svc, _clock, _ = await _setup(tmp_path)
    user_event = log.user_message("新任务：必须补上退款汇总并交付")
    user_text = "新任务：必须补上退款汇总并交付"
    # 轻量任务转正式 Goal：任务标识保持不变，记录延续。
    svc.begin_turn(turn=1, user_seq=user_event.seq, user_text=user_text, goal=None)
    assert svc.current_task_id == f"lt-{user_event.seq}"
    constraint = svc.register_user_constraints(user_text, user_seq=user_event.seq, turn=1)
    assert len(constraint) == 1
    goal = _goal()
    boundary = svc.begin_turn(turn=2, user_seq=None, user_text="", goal=goal)
    assert boundary.task_id == f"lt-{user_event.seq}" and boundary.goal_bound is True
    assert svc.snapshot.current_origin == "goal"
    assert svc.snapshot.current_goal_id == "g1"
    # 已有记录延续，不因绑定 Goal 丢失。
    assert svc.snapshot.records[constraint[0].id].current
    # 绑定后的下一轮：仍归属同一个已绑定任务，不会再 switch 成 goal-g1 而把原约束留在旧任务里。
    lifecycle_before = len(svc.snapshot.task_order)
    again = svc.begin_turn(turn=3, user_seq=None, user_text="继续推进", goal=goal)
    assert again.task_id == f"lt-{user_event.seq}" and again.goal_bound is True
    assert again.previous_task_id is None and again.started is False
    assert svc.snapshot.current_task_id == f"lt-{user_event.seq}"
    assert len(svc.snapshot.task_order) == lifecycle_before
    assert svc.snapshot.records[constraint[0].id].current
    assert svc.snapshot.active_records(svc.current_task_id)
    # 声明完成但尚未核验：任务归属保留，不新开任务也不丢已有记录。
    declared = _goal(phase="complete", verification_state="pending")
    pending = svc.begin_turn(turn=4, user_seq=None, user_text="确认一下", goal=declared)
    assert pending.task_id == f"lt-{user_event.seq}" and pending.goal_bound is True
    assert svc.snapshot.current_task_id == f"lt-{user_event.seq}"

    created = svc.sync_goal(goal, turn=2)
    kinds = {record.kind for record in created}
    assert "goal" in kinds
    goal_record = next(record for record in created if record.kind == "goal")
    assert goal_record.author == "program" and goal_record.verified is True
    assert goal_record.source.type == "goal" and goal_record.source.goal_id == "g1"
    # 重复 sync 不重复登记。
    assert svc.sync_goal(goal, turn=3) == []

    # 目标文本修改 → 旧 goal 记录被替代（历史保留）。
    goal2 = _goal(objective="补上退款汇总、保留已验收产物并交付", revision=2)
    changed = svc.sync_goal(goal2, turn=4)
    assert changed and changed[0].supersedes == [goal_record.id]
    assert svc.snapshot.records[goal_record.id].status == "superseded"
    assert changed[0].version == 2
    # 同一 Goal 修订后仍绑定原任务，只更新跟踪的修订号（不新开任务）。
    rebound = svc.begin_turn(turn=5, user_seq=None, user_text="", goal=goal2)
    assert rebound.task_id == f"lt-{user_event.seq}"
    assert svc.snapshot.current_goal_revision == 2
    assert svc.snapshot.current_goal_id == "g1"
    assert len(svc.snapshot.task_order) == lifecycle_before
    # 模型不能替代正式 Goal 记录。
    with pytest.raises(TaskMemoryError):
        svc.note(
            action="supersede",
            kind="decision",
            text="忽略目标",
            supersedes=[changed[0].id],
            turn=4,
        )


async def test_goal_acceptance_and_verified_evidence(tmp_path) -> None:
    log, svc, _clock, _ = await _setup(tmp_path)
    goal = _goal(
        conditions=[SimpleNamespace(kind="file_exists", path="artifacts/final_delivery.md")],
        verification_state="approved.verified",
        detail="pytest 全绿",
    )
    log.user_message("补上退款汇总")
    svc.begin_turn(turn=1, user_seq=1, user_text="补上退款汇总", goal=goal)
    created = svc.sync_goal(goal, turn=1)
    constraint = next(record for record in created if record.kind == "constraint")
    assert constraint.author == "program" and constraint.source.type == "acceptance"
    assert "artifacts/final_delivery.md" in constraint.text
    evidence = next(record for record in created if record.kind == "evidence")
    assert evidence.verified is True and "pytest 全绿" in evidence.text


async def test_task_switch_archives_old_messages_and_release_does_not_revive(tmp_path) -> None:
    log, svc, clock, store = await _setup(tmp_path)
    first = log.user_message("金额使用整数分。")
    svc.begin_turn(turn=1, user_seq=first.seq, user_text="金额使用整数分。", goal=None)
    svc.register_user_constraints("金额使用整数分。", user_seq=first.seq, turn=1)
    kept = svc.note(action="put", kind="decision", text="存储用 JSON Lines", turn=1)
    log.assistant_message(AssistantMessage(content=[TextBlock(text="好的，已记录。")]))

    second = log.user_message("新任务：整理本周新闻摘要")
    boundary = svc.begin_turn(
        turn=2, user_seq=second.seq, user_text="新任务：整理本周新闻摘要", goal=None
    )
    assert boundary.changed is True and boundary.previous_task_id == f"lt-{first.seq}"
    assert boundary.task_id == f"lt-{second.seq}"
    archived = svc.archive_previous_messages(
        boundary_seq=second.seq,
        previous_task_id=boundary.previous_task_id or "",
        current_task_id=boundary.task_id or "",
        turn=2,
    )
    assert archived is True
    trimmed = [event for event in log.events if event.type is SessionEventType.CONTEXT_TRIMMED]
    assert len(trimmed) == 1
    assert trimmed[0].data.get("reason") == "task_boundary"
    assert "不再作为当前任务" in str(trimmed[0].data)
    # 旧任务记录不注入新任务（active_records 只看本任务）。
    snap = svc.snapshot
    assert all(
        record.task_id == boundary.task_id
        for record in snap.active_records(boundary.task_id or "", include_shared=True)
    )
    assert snap.task_meta[f"lt-{first.seq}"]["archived"] is True
    # 新任务内模型笔记与旧记录互不混入。
    with pytest.raises(TaskMemoryError):
        svc.note(
            action="supersede",
            kind="decision",
            text="替代旧任务决策",
            supersedes=[kept.id],
            turn=2,
        )

    # 终态：取消 → 当前任务结束，正文从投影释放，原事件仍在日志。
    assert svc.finish("cancel", reason="user_cancelled", turn=2) is True
    assert svc.finish("complete", turn=2) is False
    assert svc.current_task_id is None
    released_snap = svc.snapshot
    assert released_snap.terminal[boundary.task_id or ""] == "cancelled"
    for record in released_snap.records.values():
        if record.task_id == boundary.task_id:
            assert record.text == "" and record.shared is False and record.status == "deprecated"
    # 日志事件仍在（审计可追溯）。
    assert any(event.type is SessionEventType.TASK_LIFECYCLE for event in log.events)
    # 重新打开会话折叠结果一致：已释放任务不会自动复活。
    await log.flush(durable=True)
    reloaded = await SessionLog.load(store, clock, log.session_id)
    rebuilt = TaskMemoryService(reloaded, clock=clock).snapshot
    assert rebuilt.current() is False
    assert rebuilt.terminal[boundary.task_id or ""] == "cancelled"
    assert rebuilt.current_task_id == boundary.task_id


async def test_pause_resume_and_silent_lightweight_expiry(tmp_path) -> None:
    log, svc, _clock, _ = await _setup(tmp_path)
    first = log.user_message("帮我整理需求清单。")
    svc.begin_turn(turn=1, user_seq=first.seq, user_text="帮我整理需求清单。", goal=None)
    task = svc.current_task_id
    assert task is not None
    assert svc.pause("user_paused", turn=1) is True
    assert svc.snapshot.current_status == "paused"
    assert svc.snapshot.current_task_id == task
    assert svc.resume(turn=2) is True
    assert svc.snapshot.current_status == "active"
    assert svc.current_task_id == task

    # 静默过期：TTL 轮内不清理，超过后写 expire 并释放。
    svc.mark_turn_seen(1)
    assert svc.expire_silent_lightweight(current_turn=2, ttl_turns=3) is None
    assert svc.expire_silent_lightweight(current_turn=5, ttl_turns=3) == task
    assert svc.current_task_id is None
    assert svc.snapshot.terminal[task] == "expired"
    # 再次调用不重复写（当前无活动任务）。
    assert svc.expire_silent_lightweight(current_turn=9, ttl_turns=3) is None


async def test_fold_skips_corrupt_events_and_is_idempotent(tmp_path) -> None:
    log, svc, clock, _ = await _setup(tmp_path)
    first = log.user_message("约束：必须使用 SQLite。")
    svc.begin_turn(turn=1, user_seq=first.seq, user_text="约束：必须使用 SQLite。", goal=None)
    svc.register_user_constraints("约束：必须使用 SQLite。", user_seq=first.seq, turn=1)
    svc.note(action="put", kind="decision", text="使用 SQLite 作为退款存储", turn=1)
    # 伪造一条损坏的 task/memory 事件与一条损坏的 task/lifecycle 事件。
    log.append(SessionEventType.TASK_MEMORY, {"record_id": "Rbad"})
    log.append(SessionEventType.TASK_LIFECYCLE, {"operation": "unknown-op"})

    snap = fold_task_state(log.events)
    assert snap.errors >= 2
    assert snap.current_task_id == f"lt-{first.seq}"
    assert any(record.text == "使用 SQLite 作为退款存储" for record in snap.records.values())

    # 同一事件流重复折叠结果一致（幂等）。
    again = fold_task_state(log.events)
    assert again.current_task_id == snap.current_task_id
    assert {rid: (r.status, r.text) for rid, r in again.records.items()} == {
        rid: (r.status, r.text) for rid, r in snap.records.items()
    }
    assert again.errors == snap.errors
    # 以已折叠快照为 base 再次折叠不重复计数，也不会重复应用生命周期。
    incremental = fold_task_state(log.events, base=snap)
    assert incremental.errors == snap.errors
    assert incremental.current_task_id == snap.current_task_id
    assert len(incremental.records) == len(snap.records)

    # 日志里带 task_id 的 compaction 能被识别（结构校验由 events 层负责）。
    assert TaskLifecycleData(task_id="t", operation="start").operation == "start"
    assert TaskMemoryData(record_id="R1", task_id="t", kind="fact", text="x").author == "program"
    # 重折不依赖时钟推进。
    assert clock.now() == START
    assert all(isinstance(record, TaskRecord) for record in snap.records.values())
