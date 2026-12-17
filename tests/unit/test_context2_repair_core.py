"""UA-2 认知专项修复核心契约测试（任务 01 / 03 / 04 纯逻辑层）。

覆盖：
- 需求登记：多句/分号/否定/无固定标记词、一条消息多个要求、最新修订替代旧约束、
  复合历史记录只替代相关条款、歧义保留双方并待确认、模型提议替代的程序校验；
- 任务状态渲染：分歧双向标注、最新变更与出处可见、被替代内容只作历史；
- 压缩继承与降级：条件化回填、有界、降级摘要带原因与失效信息过滤。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from universal_agent.agent.context.builder.compact import (
    CompactionPlan,
    carry_protected,
    deterministic_summary,
)
from universal_agent.agent.context.builder.task_state import render_task_state
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.context.session.task_memory import (
    TaskMemoryError,
    TaskMemoryService,
)
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id

START = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)


async def _setup(tmp_path):
    clock = FrozenClock(start=START)
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(store, clock, session_id=new_session_id(), cwd=str(tmp_path))
    svc = TaskMemoryService(log, clock=clock)
    return log, svc


def _start(log, svc, text: str, *, turn: int = 1):
    event = log.user_message(text)
    boundary = svc.begin_turn(turn=turn, user_seq=event.seq, user_text=text, goal=None)
    return event, boundary


async def test_constraints_multisentence_and_explicit_change_supersedes(tmp_path) -> None:
    log, svc = await _setup(tmp_path)
    first = (
        "存储先用 JSON Lines 导出。金额必须使用整数分；不要用浮点数。"
        "所有产出写到 artifacts/final_delivery.md。"
    )
    ev1, _ = _start(log, svc, first, turn=1)
    records = svc.register_user_constraints(first, user_seq=ev1.seq, turn=1)
    texts = [r.text for r in records]
    assert len(records) == 4
    assert "存储先用 JSON Lines 导出" in texts
    assert "金额必须使用整数分" in texts
    assert "不要用浮点数" in texts
    assert "所有产出写到 artifacts/final_delivery.md" in texts
    assert all(r.author == "user" and r.kind == "constraint" and r.verified for r in records)
    assert all(r.source.seq == ev1.seq for r in records)

    # 用户明确变更（点名旧对象 JSON Lines）：新要求替代旧存储约束，无关约束继续有效。
    second = "不再使用 JSON Lines，存储改用 SQLite，数据文件写到 data/ledger.db。"
    ev2, _ = _start(log, svc, second, turn=2)
    created = svc.register_user_constraints(second, user_seq=ev2.seq, turn=2)
    assert len(created) == 1
    new = created[0]
    assert (
        new.author == "user"
        and new.text == "不再使用 JSON Lines，存储改用 SQLite，数据文件写到 data/ledger.db"
    )
    assert new.source.seq == ev2.seq
    snap = svc.snapshot
    old_storage = next(r for r in snap.records.values() if r.text == "存储先用 JSON Lines 导出")
    assert old_storage.status == "superseded" and old_storage.superseded_by == new.id
    active_texts = {r.text for r in snap.active_records(snapshot_task(svc))}
    assert "金额必须使用整数分" in active_texts
    assert "不要用浮点数" in active_texts
    assert "所有产出写到 artifacts/final_delivery.md" in active_texts
    assert "存储先用 JSON Lines 导出" not in active_texts


def snapshot_task(svc: TaskMemoryService) -> str:
    task = svc.current_task_id
    assert task is not None
    return task


async def test_ambiguous_change_keeps_both_and_records_pending_question(tmp_path) -> None:
    log, svc = await _setup(tmp_path)
    first = "导出文件放到 artifacts/out.md。不要改动历史日志。"
    ev1, _ = await _turn(log, svc, first, turn=1)
    svc.register_user_constraints(first, user_seq=ev1.seq, turn=1)

    # 新要求只与"导出/历史"有弱关联，无法确定要修订哪一条：两条旧约束都保留并标分歧。
    second = "导出改用新的归档目录 outputs/。"
    ev2, _ = await _turn(log, svc, second, turn=2)
    created = svc.register_user_constraints(second, user_seq=ev2.seq, turn=2)
    assert any(r.kind == "constraint" and r.author == "user" for r in created)
    assert any(r.kind == "open_question" and r.author == "program" for r in created)
    snap = svc.snapshot
    old_ids = [r.id for r in snap.records.values() if r.kind == "constraint" and r.author == "user"]
    assert len(old_ids) == 3  # 两条旧约束均未删除 + 新约束
    rendered = render_task_state(
        snap,
        current_task_id=snapshot_task(svc),
        origin="lightweight",
        max_core_chars=2000,
        max_dynamic_chars=1200,
    )
    assert rendered.core is not None and rendered.dynamic is not None
    assert rendered.core.count("⚠与") >= 2  # 新旧两侧都带分歧标注
    assert "待确认" in rendered.dynamic and "导出改用新的归档目录" in rendered.dynamic


async def _turn(log, svc, text: str, *, turn: int):
    event = log.user_message(text)
    svc.begin_turn(turn=turn, user_seq=event.seq, user_text=text, goal=None)
    return event, event


async def test_composite_history_record_only_replaces_related_clause(tmp_path) -> None:
    log, svc = await _setup(tmp_path)
    ev, _ = _start(log, svc, "存储格式采用 JSON Lines；金额必须用整数分", turn=1)
    task = ev.seq and svc.current_task_id
    assert task is not None
    # 模拟历史遗留的复合记录（一条记录里混着两个独立要求）。
    composite = svc._write_user_constraint(
        task=task,
        sentence="存储格式采用 JSON Lines；金额必须用整数分",
        user_seq=ev.seq,
        turn=1,
    )
    assert composite is not None
    assert composite.id in {r.id for r in svc._active_user_constraints(task)}

    second = "存储格式从 JSON Lines 改用 SQLite，写到 data/ledger.db。"
    sentence = second.rstrip("。")
    ev2 = log.user_message(second)
    svc.begin_turn(turn=2, user_seq=ev2.seq, user_text=second, goal=None)
    created = svc.register_user_constraints(second, user_seq=ev2.seq, turn=2)
    new = next(r for r in created if r.kind == "constraint" and r.text == sentence)
    snap = svc.snapshot
    old = snap.records[composite.id]
    assert old.status == "superseded" and old.superseded_by == new.id
    active_texts = {r.text for r in snap.active_records(snapshot_task(svc))}
    assert "金额必须用整数分" in active_texts  # 无关条款被保留
    assert sentence in active_texts


async def test_model_supersede_proposal_validated_against_evidence_object_and_version(
    tmp_path,
) -> None:
    log, svc = await _setup(tmp_path)
    first = (
        "所有产出写到 artifacts/final_delivery.md。金额必须使用整数分。旧存储使用 JSON Lines 导出。"
    )
    ev1, _ = _start(log, svc, first, turn=1)
    constraints = svc.register_user_constraints(first, user_seq=ev1.seq, turn=1)
    amount = next(r for r in constraints if "金额" in r.text)
    output = next(r for r in constraints if "final_delivery" in r.text)
    storage = next(r for r in constraints if "JSON Lines" in r.text)

    # 第二轮的用户修订由模型通过 task_note 提出语义关联（这里不经过程序自动替代）。
    second = "数据改用 SQLite 写到 data/ledger.db，替换旧的 JSON Lines 导出。"
    ev2 = log.user_message(second)
    svc.begin_turn(turn=2, user_seq=ev2.seq, user_text=second, goal=None)

    # 没有证据 / 证据不含原文：拒绝。
    with pytest.raises(TaskMemoryError):
        svc.note(
            action="supersede",
            kind="decision",
            text="数据改用 SQLite 写到 data/ledger.db",
            supersedes=[storage.id],
            turn=2,
        )
    with pytest.raises(TaskMemoryError):
        svc.note(
            action="supersede",
            kind="decision",
            text="数据改用 SQLite 写到 data/ledger.db",
            supersedes=[storage.id],
            evidence=[f"seq:{ev1.seq}"],
            turn=2,
        )
    # 证据原文存在且较新，但与被替代记录对象无关联（错误替代）：拒绝。
    with pytest.raises(TaskMemoryError):
        svc.note(
            action="supersede",
            kind="decision",
            text="数据改用 SQLite 写到 data/ledger.db",
            supersedes=[amount.id],
            evidence=[f"seq:{ev2.seq}"],
            turn=2,
        )
    assert svc.snapshot.records[amount.id].status == "active"
    assert svc.snapshot.records[output.id].status == "active"

    # 正确替代：程序校验通过，写为 user 权威记录并保留旧版本。
    written = svc.note(
        action="supersede",
        kind="decision",
        text="数据改用 SQLite 写到 data/ledger.db",
        supersedes=[storage.id],
        evidence=[f"seq:{ev2.seq}"],
        turn=2,
    )
    assert written.author == "user" and written.kind == "constraint"
    assert written.source.seq == ev2.seq
    assert written.version == 1 + svc.snapshot.records[storage.id].version
    assert svc.snapshot.records[storage.id].status == "superseded"
    assert svc.snapshot.records[storage.id].superseded_by == written.id
    # 无关限制仍生效，且不能被一起替代（每个目标逐一校验）。
    assert svc.snapshot.records[amount.id].status == "active"
    assert svc.snapshot.records[output.id].status == "active"
    with pytest.raises(TaskMemoryError):
        svc.note(
            action="supersede",
            kind="decision",
            text="数据改用 SQLite 写到 data/ledger.db",
            supersedes=[storage.id, amount.id],
            evidence=[f"seq:{ev2.seq}"],
            turn=2,
        )


async def test_turn_outcome_is_idempotent_and_marks_pending_side_effects(tmp_path) -> None:
    log, svc = await _setup(tmp_path)
    ev, _ = _start(log, svc, "重写存储并重验测试。", turn=1)
    first = svc.register_turn_outcome(
        turn=1,
        reason="blocked",
        steps=24,
        error_code="UNKNOWN",
        error_message="step budget exhausted (24)",
        done_todos=["写回归测试"],
        pending_todos=["重跑全部测试"],
        pending_side_effects=["write_file[c9]"],
        source_seq=ev.seq,
    )
    assert len(first) == 2
    progress = next(r for r in first if r.kind == "progress")
    assert progress.author == "program" and progress.verified is False
    assert "上次运行未正常结束" in progress.text and "step budget exhausted" in progress.text
    assert "未决副作用" in progress.text
    pending = next(r for r in first if r.kind == "open_question")
    assert "write_file[c9]" in pending.text and pending.conflicts_with == []
    # 同一 turn 幂等，不重复写。
    assert svc.register_turn_outcome(turn=1, reason="blocked", steps=24, source_seq=ev.seq) == []
    # 取消只作记录，不自动续跑（记录写明不会自动续跑），completed 不写。
    ev2 = log.user_message("继续")
    svc.begin_turn(turn=2, user_seq=ev2.seq, user_text="继续", goal=None)
    aborted = svc.register_turn_outcome(turn=2, reason="aborted", steps=3, source_seq=ev2.seq)
    assert any("不会自动续跑" in r.text for r in aborted)
    assert svc.register_turn_outcome(turn=3, reason="completed", steps=1, source_seq=ev2.seq) == []


def test_carry_protected_conditional_idempotent_and_bounded() -> None:
    previous = (
        "【进展】\n- 旧进展完成\n"
        "【未完成】\n- 迁移到 ledger.db 并重验测试\n- 补充导出校验\n"
        "【关键决定】\n- 存储使用 SQLite\n- 导出使用 JSON Lines"
    )
    summary = (
        "【进展】\n- 用户已修订存储要求：存储改用 SQLite（取代 JSON Lines）\n"
        "【未完成】\n- 迁移到 ledger.db 并重验测试\n"
        "【关键决定】\n- 存储已改为 SQLite，原 JSON Lines 导出已作废"
    )
    carried, restored = carry_protected(previous, summary)
    # 仍有效的未完成继续保留；被否定的旧决定不再作为现行事实回填。
    assert "补充导出校验" in carried
    assert "导出使用 JSON Lines" not in carried
    assert "补充导出校验" in restored
    # 幂等：再补一次不会重复。
    again, restored_again = carry_protected(previous, carried)
    assert again == carried and restored_again == []
    # 有界：单段最多 max_items 条。
    many = "【进展】\n- x\n【未完成】\n" + "\n".join(f"- 待办 {i}" for i in range(20))
    bounded, _ = carry_protected(many, "【进展】\n- 新进展\n【未完成】\n- 待办 0", max_items=3)
    assert sum(1 for line in bounded.splitlines() if line.startswith("- 待办 ")) <= 3


def test_deterministic_summary_reports_reason_and_drops_stale() -> None:
    plan = CompactionPlan(
        start_seq=0,
        end_seq=4,
        before_chars=800,
        units=4,
        transcript="[user] 金额必须使用整数分\n[固件] 旧的导出格式是 JSON Lines\n已通过全部测试",
        carried=(
            "【进展】\n- 已有进展\n"
            "【未完成】\n- 迁移到 ledger.db 并重验测试\n- 旧的 JSON Lines 导出\n"
            "【关键决定】\n- 存储使用 SQLite"
        ),
    )
    task_state = (
        "任务：lt-1（轻量任务）\n关键约束（权威原文）：\n- [R1] 金额必须使用整数分\n"
        "- [R2] 存储改用 SQLite（旧 JSON Lines 已作废）"
    )
    text = deterministic_summary(plan, 800, task_state=task_state, reason="timeout")
    assert "摘要生成降级：摘要调用超时" in text
    assert "【进展】" in text and "【未完成】" in text and "【关键决定】" in text
    assert "旧的 JSON Lines 导出" not in text  # 已作废条目不锁存
    assert "存储改用 SQLite" in text
    assert "金额必须使用整数分" in text
    # 无外部模型改写标记 + 有界（给定小上限时仍保留降级标记）。
    tight = deterministic_summary(plan, 240, task_state=task_state, reason="max_tokens")
    assert len(tight) <= 260 and "摘要生成降级：摘要输出触顶" in tight
    # 空 transcript 且无 carried → 无材料可降级。
    empty_plan = CompactionPlan(start_seq=0, end_seq=1, before_chars=10, units=1, transcript="")
    assert deterministic_summary(empty_plan, 100, reason="empty") != ""


def test_deterministic_summary_drops_missing_item_once_transcript_reports_it_exists() -> None:
    """工具结果已报告对象存在时，继承摘要里的“尚未创建/未完成”不得继续出现。"""
    plan = CompactionPlan(
        start_seq=0,
        end_seq=8,
        before_chars=2000,
        units=8,
        transcript=(
            "[tool] tests/ 已存在并包含 9 个测试，其中 5 个通过；已生成 artifacts/p01_schema.md\n"
            "[user] 继续，不要重复提示预算。"
        ),
        carried="【进展】\n- P01 已生成\n【未完成】\n- tests/ 尚未创建\n- 旧存储实现待替换\n",
    )
    text = deterministic_summary(plan, 900, reason="timeout")
    assert "摘要生成降级" in text
    assert "tests/ 尚未创建" not in text
    assert "旧存储实现待替换" in text
    # 同一规则也适用于被继承条目的条件化补回。
    carried, _restored = carry_protected(
        "【未完成】\n- tests/ 尚未创建\n- 权限收尾待补",
        "【进展】\n- 工具确认 tests/ 已存在并包含测试\n【未完成】\n- 仅保留新条目",
        context_text="tool: tests/ 已存在并包含 9 个测试",
    )
    assert "tests/ 尚未创建" not in carried and "权限收尾待补" in carried


async def test_routine_progress_sentences_are_not_registered_as_constraints(tmp_path) -> None:
    log, svc = await _setup(tmp_path)
    first = (
        "硬性约束：\n"
        "- 存储格式采用 JSON Lines，路径 data/ledger.jsonl。\n"
        "- 金额必须用整数分存储，禁止浮点数。\n"
        "第2轮：继续推进日常进度记录，保持任务连续性。\n"
        "turn2.1 核对工作区文件清单与进度编号，确认没有越界写入或临时残留，"
        "并复核上一阶段记录的关键字保持一致。\n"
        "请通过 shell 写入 artifacts/side_effect.txt 作为标记，然后等待 120 秒。"
    )
    ev, _ = _start(log, svc, first, turn=1)
    records = svc.register_user_constraints(first, user_seq=ev.seq, turn=1)
    texts = [r.text for r in records]
    assert any("存储格式采用 JSON Lines" in text for text in texts)
    assert any("金额必须用整数分存储" in text for text in texts)
    assert not any("保持任务连续性" in text for text in texts)
    assert not any("越界写入" in text for text in texts)
    assert not any("side_effect.txt" in text for text in texts)

    # 真修订仍被登记并替代旧存储约束；"请重写…"带硬性要求信号，即使以叙述动词开头也保留。
    second = (
        "第4轮需求修订：存储不再使用 JSON Lines，改用 SQLite，读写 data/ledger.db。"
        "请重写受影响的存储实现并重跑受影响的测试。"
    )
    ev2, _ = _start(log, svc, second, turn=2)
    created = svc.register_user_constraints(second, user_seq=ev2.seq, turn=2)
    assert any("SQLite" in r.text for r in created)
    assert any("请重写受影响的存储实现" in r.text for r in created)
    snap = svc.snapshot
    old = next(
        r for r in snap.records.values() if "JSON Lines" in r.text and r.kind == "constraint"
    )
    assert old.status == "superseded"


async def test_core_prioritizes_newest_constraint_under_tight_budget(tmp_path) -> None:
    log, svc = await _setup(tmp_path)
    first = (
        "金额必须用整数分存储，禁止浮点数。导出格式采用 CSV，带表头。"
        "所有报告必须用中文输出。报告文件必须使用 UTF-8 编码，禁止 BOM。"
    )
    ev1, _ = _start(log, svc, first, turn=1)
    svc.register_user_constraints(first, user_seq=ev1.seq, turn=1)
    second = "存储不再使用 JSON Lines，改用 SQLite，读写 data/ledger.db。"
    ev2 = log.user_message(second)
    svc.begin_turn(turn=2, user_seq=ev2.seq, user_text=second, goal=None)
    svc.register_user_constraints(second, user_seq=ev2.seq, turn=2)

    rendered = render_task_state(
        svc.snapshot,
        current_task_id=svc.current_task_id,
        origin="lightweight",
        goal=None,
        user_request=None,
        max_core_chars=330,
    )
    core = rendered.core or ""
    assert "SQLite" in core and "data/ledger.db" in core
    # 装不下的旧约束不静默消失：有缩略回查入口或明确未展开计数。
    assert rendered.counts["constraints"] == 5
    assert "缩略，回查见记录号/seq" in core or "另有" in core or rendered.counts["core_shrunk"] > 0


async def test_restated_restriction_kept_and_new_requirement_visible_without_note(tmp_path) -> None:
    log, svc = await _setup(tmp_path)
    first = "导出格式采用 CSV，带表头。金额必须用整数分表示，禁止浮点数运算。"
    ev1, _ = _start(log, svc, first, turn=1)
    svc.register_user_constraints(first, user_seq=ev1.seq, turn=1)

    second = "导出格式从 CSV 改为 JSON，但金额仍必须用整数分表示，禁止浮点数运算。"
    ev2, _ = _start(log, svc, second, turn=2)
    created = svc.register_user_constraints(second, user_seq=ev2.seq, turn=2)
    snap = svc.snapshot
    csv_record = next(r for r in snap.records.values() if r.text == "导出格式采用 CSV，带表头")
    amount = next(
        r for r in snap.records.values() if r.text == "金额必须用整数分表示，禁止浮点数运算"
    )
    # 同句重述仍有效的限制：替代目标只能是 CSV 导出格式，金额约束不得被相似度顶替。
    assert csv_record.status == "superseded"
    assert amount.status == "active"
    new = next(r for r in created if r.kind == "constraint")
    assert new.supersedes == [csv_record.id] and new.source.seq == ev2.seq
    # 模型未调用 task_note，新要求仍在任务状态（实际请求核心块）可见并带出处。
    rendered = render_task_state(
        snap,
        current_task_id=snapshot_task(svc),
        origin="lightweight",
        max_core_chars=2000,
        max_dynamic_chars=1200,
    )
    core = rendered.core or ""
    assert "导出格式从 CSV 改为 JSON" in core and f"seq={ev2.seq}" in core
    assert "禁止浮点数运算" in core

    # 新变更对象在旧记录中不存在且同句只部分重述金额限制：不得误替代金额约束。
    third = "把输出前缀改为 CNY，金额仍必须用整数分。"
    ev3, _ = _start(log, svc, third, turn=3)
    svc.register_user_constraints(third, user_seq=ev3.seq, turn=3)
    assert svc.snapshot.records[amount.id].status == "active"


async def test_discussion_and_high_similarity_do_not_supersede(tmp_path) -> None:
    log, svc = await _setup(tmp_path)
    first = "存储格式采用 JSON Lines，路径 data/ledger.jsonl。导出格式采用 CSV，带表头。"
    ev1, _ = _start(log, svc, first, turn=1)
    svc.register_user_constraints(first, user_seq=ev1.seq, turn=1)
    for turn, text in (
        (2, "我在考虑要不要把存储改成 SQLite，先不要动实现。"),
        (3, "如果改成 SQLite 会怎样？"),
        (4, "也许以后会改成 SQLite，现在先保持 JSON Lines。"),
        (5, "存储要不要改成 SQLite？"),
    ):
        event = log.user_message(text)
        svc.begin_turn(turn=turn, user_seq=event.seq, user_text=text, goal=None)
        svc.register_user_constraints(text, user_seq=event.seq, turn=turn)
    snap = svc.snapshot
    storage = next(
        r
        for r in snap.records.values()
        if r.text == "存储格式采用 JSON Lines，路径 data/ledger.jsonl"
    )
    assert storage.status == "active"
    # 讨论中的明确限制子句保留；讨论/假设本身不登记、不触发替代。
    assert any(r.text == "先不要动实现" and r.status == "active" for r in snap.records.values())
    assert not any("如果改成 SQLite" in r.text for r in snap.records.values())
    assert not any("要不要改成" in r.text for r in snap.records.values())

    # 相似度高但没有明确变更信号：只登记新要求，不替代旧要求。
    similar = "导出格式 CSV 的表头需要保持中文字段名。"
    ev6 = log.user_message(similar)
    svc.begin_turn(turn=6, user_seq=ev6.seq, user_text=similar, goal=None)
    svc.register_user_constraints(similar, user_seq=ev6.seq, turn=6)
    snap = svc.snapshot
    export = next(r for r in snap.records.values() if r.text == "导出格式采用 CSV，带表头")
    assert export.status == "active"
    assert any(r.text == "导出格式 CSV 的表头需要保持中文字段名" for r in snap.records.values())
