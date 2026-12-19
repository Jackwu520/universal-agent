"""Context 2.0 任务状态注入块测试：核心块、动态块、预算与终态。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from universal_agent.agent.context.builder.task_state import (
    build_strategy_hint,
    render_task_state,
)
from universal_agent.agent.context.session.log import SessionLog
from universal_agent.agent.context.session.store import JsonlStore
from universal_agent.agent.context.session.task_memory import TaskMemoryService
from universal_agent.agent.intelligence.contracts.types import TextBlock, ToolResultMessage
from universal_agent.agent.kernel.types.clock import FrozenClock
from universal_agent.agent.kernel.types.ids import new_session_id
from universal_agent.agent.kernel.types.todo import TodoItem, TodoStatus

START = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


async def _service(tmp_path):
    clock = FrozenClock(start=START)
    store = JsonlStore(tmp_path / "sessions")
    log = await SessionLog.create(store, clock, session_id=new_session_id(), cwd=str(tmp_path))
    return log, TaskMemoryService(log, clock=clock), clock


async def test_core_has_goal_source_constraints_and_todo_is_not_evidence(tmp_path) -> None:
    log, svc, _ = await _service(tmp_path)
    text = "金额使用整数分。退款汇总必须输出到 artifacts/final_delivery.md。"
    ev = log.user_message(text)
    svc.begin_turn(turn=1, user_seq=ev.seq, user_text=text, goal=None)
    svc.register_user_constraints(text, user_seq=ev.seq, turn=1)
    svc.note(action="put", kind="decision", text="存储改用 SQLite", turn=1)

    todos = [
        TodoItem(content="补退款汇总", status=TodoStatus.IN_PROGRESS),
        TodoItem(content="写回归测试", status=TodoStatus.COMPLETED),
    ]
    rendered = render_task_state(
        svc.snapshot,
        current_task_id=svc.current_task_id,
        origin="lightweight",
        goal=None,
        todos=todos,
        user_request="补上退款汇总并交付",
        user_request_seq=ev.seq,
        focus_text="退款 SQLite 汇总",
    )
    core = rendered.core or ""
    assert f"任务：lt-{ev.seq}（轻量任务）" in core
    assert f"目标（原始任务消息 [seq={ev.seq}]）：补上退款汇总并交付" in core
    assert "当前子任务：补退款汇总" in core
    assert "关键约束（权威原文，不得被模型笔记改写）：" in core
    assert "金额使用整数分" in core
    assert "退款汇总必须输出到 artifacts/final_delivery.md" in core
    assert "已完成步骤（TODO 勾选，仅代表计划状态，不是验收证据）：写回归测试" in core
    # 用户的约束排在前面，且没有把 TODO 勾选冒充成验收证据。
    assert core.index("金额使用整数分") < core.index("退款汇总必须输出到")
    assert "核验通过" not in core
    dynamic = rendered.dynamic or ""
    assert "有效决策：存储改用 SQLite" in dynamic
    assert "作者=model" in dynamic  # 作者标注
    assert rendered.notes and "不是新指令" in rendered.notes[0]
    assert rendered.counts["constraints"] == 2


async def test_program_verified_evidence_and_goal_header(tmp_path) -> None:
    log, svc, _ = await _service(tmp_path)
    goal = SimpleNamespace(
        id="g1",
        objective="补上退款汇总并交付",
        revision=2,
        phase="in_progress",
        acceptance=SimpleNamespace(
            conditions=[SimpleNamespace(kind="file_exists", path="artifacts/final_delivery.md")],
            version=1,
        ),
        verification=SimpleNamespace(state="pending", detail=""),
    )
    text = "必须保留已验收产物。"
    ev = log.user_message(text)
    svc.begin_turn(turn=1, user_seq=ev.seq, user_text=text, goal=goal)
    svc.register_user_constraints(text, user_seq=ev.seq, turn=1)
    svc.sync_goal(goal, turn=1)
    ran = log.tool_result(
        ToolResultMessage(tool_call_id="c1", content=[TextBlock(text="12 passed")], is_error=False)
    )
    svc.register_tool_result(
        tool="shell",
        tool_call_id="c1",
        seq=ran.seq,
        is_error=False,
        code=None,
        content="12 passed\n",
        arguments={"command": "python -m pytest -q"},
        turn=1,
        step=1,
    )
    rendered = render_task_state(
        svc.snapshot,
        current_task_id=svc.current_task_id,
        origin="goal",
        goal=goal,
        todos=[],
        user_request=None,
        max_core_chars=2000,
    )
    core = rendered.core or ""
    assert "（正式 Goal） · 修订 2 · 阶段 in_progress" in core
    assert "目标：补上退款汇总并交付" in core
    assert "验收条件：artifacts/final_delivery.md 存在" in core
    assert "命令执行成功：python -m pytest -q（12 passed）" in core
    assert "程序登记" in core
    # 用户原文约束排在程序验收条件之前。
    assert core.index("必须保留已验收产物") < core.index("验收条件：")


async def test_dynamic_conflict_budget_omission_and_terminal_release(tmp_path) -> None:
    log, svc, _ = await _service(tmp_path)
    ev = log.user_message("记录决策与失败。")
    svc.begin_turn(turn=1, user_seq=ev.seq, user_text="记录决策与失败。", goal=None)
    a = svc.note(action="put", kind="fact", text="构建目录在 build/ 下", turn=1)
    b = svc.note(
        action="conflict",
        kind="fact",
        text="构建目录在 dist/ 下",
        conflicts_with=[a.id],
        turn=1,
    )
    failed = log.tool_result(
        ToolResultMessage(tool_call_id="x", content=[TextBlock(text="boom")], is_error=True)
    )
    svc.register_tool_result(
        tool="shell",
        tool_call_id="x",
        seq=failed.seq,
        is_error=True,
        code="TOOL_FAILED",
        content="boom",
        arguments={"command": "pytest"},
        turn=1,
        step=1,
    )
    assert b.current
    full = render_task_state(
        svc.snapshot,
        current_task_id=svc.current_task_id,
        user_request="记录决策与失败。",
        user_request_seq=ev.seq,
        focus_text="构建目录",
        max_core_chars=2000,
        max_dynamic_chars=2000,
    )
    dynamic = full.dynamic or ""
    assert "存在分歧（两条均保留，待用户/主模型裁决）" in dynamic
    assert "失败记录：" in dynamic
    # 模型笔记与失败记录的冲突标注只挂在引用了冲突的那条上。
    assert "⚠与" in dynamic

    # 预算收紧：核心/动态块按优先级装箱并明确提示未展开条数。
    tight = render_task_state(
        svc.snapshot,
        current_task_id=svc.current_task_id,
        user_request="记录决策与失败。",
        user_request_seq=ev.seq,
        focus_text="构建目录",
        max_core_chars=20,
        max_dynamic_chars=120,
    )
    core = tight.core or ""
    assert "另有" in core and "任务回查" in core
    assert tight.counts["core_omitted"] >= 1
    assert tight.counts.get("dynamic_omitted", 0) >= 1
    assert "另有" in (tight.dynamic or "")

    # 取消后任务终态：不再渲染核心/动态块（已释放正文不回流）。
    svc.finish("cancel", reason="user_cancelled", turn=1)
    after = render_task_state(
        svc.snapshot,
        current_task_id=f"lt-{ev.seq}",
        user_request="记录决策与失败。",
        user_request_seq=ev.seq,
    )
    assert after.core is None and after.dynamic is None


async def test_strategy_hint_comes_from_facts_and_is_injected(tmp_path) -> None:
    """轻量动态策略：只由任务事实生成，插进动态块，不替代事实。"""
    log, svc, _ = await _service(tmp_path)
    text = "排查连接问题。必须保留失败原因。"
    ev = log.user_message(text)
    svc.begin_turn(turn=1, user_seq=ev.seq, user_text=text, goal=None)
    svc.note(action="put", kind="failure", text="shell 调用超时", turn=1)
    svc.note(action="put", kind="progress", text="已重启服务", turn=1)
    records = svc.snapshot.active_records(svc.current_task_id, include_shared=True)

    hint = build_strategy_hint(records)
    assert hint is not None
    assert "失败记录" in hint
    assert "核验证据" in hint  # progress 且无 verified evidence

    rendered = render_task_state(
        svc.snapshot,
        current_task_id=svc.current_task_id,
        user_request=text,
        user_request_seq=ev.seq,
        strategy_hint=hint,
        max_dynamic_chars=800,
    )
    dynamic = rendered.dynamic or ""
    assert "执行策略提示（程序生成）" in dynamic
    assert "失败记录：shell 调用超时" in dynamic  # 原始事实仍完整保留
    assert "运行记录：已重启服务" in dynamic
    assert rendered.counts["strategy_hint"] == 1

    # 没有支撑事实就不生成口号；有委派能力时也不越权替用户做决定。
    assert build_strategy_hint([]) is None
    assert build_strategy_hint([], delegation_available=True) is not None
