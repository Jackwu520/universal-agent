"""任务状态注入块（Context 2.0）：把任务记忆投影渲染成有预算上限的 system 片段。

两块内容分工明确（任务书 §上下文装配/预算/失败处理）：

- **核心任务状态（core）**：精简目标、当前子任务、适用关键硬约束与真实进度。
  每次任务请求都保留；没有正式 Goal 时引用原始任务消息，不改写用户要求。
- **当前步骤动态信息（dynamic）**：当前步骤需要的有效决策、失败记录、待确认项
  与证据指针；按与当前焦点的相关性挑选并在预算内截断，信息不变时由调用方缓存。

每条都带稳定记录号与来源（`[R12]`），主模型可以自行决定是否用回查工具展开；
这里只提供事实、出处与不确定性，不写行动禁令，也不把未核验自述标成完成证据。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from universal_agent.agent.context.retrieval.hybrid import tokenize
from universal_agent.agent.context.session.task_memory import (
    TaskRecord,
    TaskSnapshot,
)

# 单行上限：防止一条超长记录吃光整个任务状态预算。
_LINE_MAX = 220
# 动态信息最多选入的记录条数（预算之外的第二重上限）。
_DYNAMIC_MAX_ITEMS = 8
_CORE_MAX_ITEMS = 24


@dataclass
class RenderedTaskState:
    core: str | None = None
    dynamic: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    cache_key: tuple[Any, ...] | None = None


def _clip(text: str, limit: int = _LINE_MAX) -> str:
    single = " ".join((text or "").split())
    if len(single) <= limit:
        return single
    return single[: limit - 1] + "…"


def _origin_label(record: TaskRecord) -> str:
    source = record.source
    bits: list[str] = []
    if source.seq is not None:
        bits.append(f"seq={source.seq}")
    if source.type:
        bits.append(source.type)
    if source.path:
        bits.append(f"path={source.path}")
    if record.author:
        bits.append(f"作者={record.author}")
    return "，".join(bits) or "程序登记"


def _conflict_suffix(record: TaskRecord, active_ids: set[str]) -> str:
    conflicting = [ref for ref in record.conflicts_with if ref in active_ids]
    if not conflicting:
        return ""
    return f" ⚠与 {', '.join(conflicting)} 存在分歧（两条均保留，待用户/主模型裁决）"


def _pack_lines(lines: Sequence[tuple[int, str]], max_chars: int) -> tuple[list[str], int]:
    """按优先级（小在前）向预算内装行；返回装下的行与未装条数。"""
    chosen: list[str] = []
    used = 0
    omitted = 0
    ordered = sorted(enumerate(lines), key=lambda item: (item[1][0], item[0]))
    accepted: set[int] = set()
    for index, (_priority, line) in ordered:
        cost = len(line) + 1
        if used + cost > max_chars:
            omitted += 1
            continue
        chosen.append(line)
        accepted.add(index)
        used += cost
    # 保持原始分组顺序输出，而不是按优先级乱序。
    ordered_chosen = [line for index, (_p, line) in enumerate(lines) if index in accepted]
    return ordered_chosen, omitted


def render_task_state(
    snapshot: TaskSnapshot,
    *,
    current_task_id: str | None,
    origin: str | None = None,
    goal: Any | None = None,
    todos: Sequence[Any] | None = None,
    user_request: str | None = None,
    user_request_seq: int | None = None,
    focus_text: str = "",
    open_question_hint: str | None = None,
    max_core_chars: int = 800,
    max_dynamic_chars: int = 1_200,
) -> RenderedTaskState:
    """从任务记忆投影渲染核心/动态两块文本。没有任务或没有任何记录时返回空。"""
    result = RenderedTaskState()
    task_id = current_task_id or snapshot.current_task_id
    if task_id is None:
        return result
    if task_id in snapshot.released or task_id in snapshot.terminal:
        return result
    records = snapshot.active_records(task_id, include_shared=True)
    if not records and goal is None and not user_request:
        return result
    active_ids = {record.id for record in records}
    origin_label = "正式 Goal" if (origin or snapshot.current_origin) == "goal" else "轻量任务"

    # —— 核心块 ——
    core_lines: list[tuple[int, str]] = []
    header = f"任务：{task_id}（{origin_label}）"
    if goal is not None:
        revision = getattr(goal, "revision", None)
        phase = getattr(goal, "phase", None)
        extra = []
        if revision is not None:
            extra.append(f"修订 {revision}")
        if phase is not None:
            extra.append(f"阶段 {phase}")
        if extra:
            header += " · " + " · ".join(extra)
    core_lines.append((0, header))

    # 目标原文：优先 Goal.objective，其次程序登记的 goal 记录，再退回原始任务消息。
    objective_text: str | None = None
    if goal is not None:
        objective = str(getattr(goal, "objective", "") or "").strip()
        if objective:
            objective_text = f"目标：{_clip(objective, 300)}"
    if objective_text is None:
        goal_records = [record for record in records if record.kind == "goal"]
        if goal_records:
            objective_text = f"目标：{_clip(goal_records[-1].text, 300)} [{goal_records[-1].id}]"
        elif user_request:
            locator = f" [seq={user_request_seq}]" if user_request_seq is not None else ""
            objective_text = f"目标（原始任务消息{locator}）：{_clip(user_request, 300)}"
    if objective_text:
        core_lines.append((1, objective_text))

    # 当前子任务：进行中的 Todo；没有则提示看本轮请求。
    current_subtask = next(
        (
            todo
            for todo in (todos or [])
            if str(getattr(todo, "status", "")).upper().endswith("IN_PROGRESS")
        ),
        None,
    )
    if current_subtask is not None:
        core_lines.append(
            (2, f"当前子任务：{_clip(str(getattr(current_subtask, 'content', '')), 160)}")
        )
    elif user_request:
        core_lines.append((3, f"当前请求：{_clip(user_request, 200)}"))

    # 硬约束：用户原文约束 + 验收条件（权威来源）排在最前。
    def _record_order(record: TaskRecord) -> tuple[int, int, str]:
        digits = record.id[1:] if record.id[1:].isdigit() else "999999"
        return (0 if record.author == "user" else 1, int(digits), record.id)

    constraints = sorted(
        {record.id: record for record in records if record.kind == "constraint"}.values(),
        key=_record_order,
    )
    if constraints:
        core_lines.append((4, "关键约束（权威原文，不得被模型笔记改写）："))
        for record in constraints[:_CORE_MAX_ITEMS]:
            suffix = _conflict_suffix(record, active_ids)
            core_lines.append(
                (
                    5,
                    f"- [{record.id}] {_clip(record.text)}（{_origin_label(record)}{suffix}）",
                )
            )

    # 真实进度：已完成的 Todo 与程序核验的完成证据分开列，绝不把打勾当验收。
    done_todos = [
        _clip(str(getattr(todo, "content", "")), 100)
        for todo in (todos or [])
        if str(getattr(todo, "status", "")).upper().endswith("COMPLETED")
    ]
    if done_todos:
        shown = done_todos[-3:]
        core_lines.append(
            (6, "已完成步骤（TODO 勾选，仅代表计划状态，不是验收证据）：" + "；".join(shown))
        )
    verified = [record for record in records if record.kind == "evidence" and record.verified]
    for record in verified[-3:]:
        core_lines.append(
            (7, f"- [{record.id}] {_clip(record.text, 180)}（程序登记，{_origin_label(record)}）")
        )

    packed_core, omitted_core = _pack_lines(core_lines, max_core_chars)
    if omitted_core:
        packed_core.append(f"（另有 {omitted_core} 条任务信息未展开，可用任务回查工具查询）")
    result.core = "\n".join(packed_core) if packed_core else None
    result.counts["core_lines"] = len(packed_core)
    result.counts["core_omitted"] = omitted_core
    result.counts["constraints"] = len(constraints)
    result.counts["records_active"] = len(records)

    # —— 当前步骤动态块 ——
    dynamic_kinds = {"decision", "failure", "open_question", "artifact", "fact"}
    dynamic_records = [
        record
        for record in records
        if record.kind in dynamic_kinds and record.id not in {r.id for r in verified}
    ]
    focus_terms = set(tokenize(focus_text or "")) | set(tokenize(user_request or ""))
    scored: list[tuple[int, int, TaskRecord]] = []
    for record in dynamic_records:
        tokens = tokenize(record.text + " " + (record.source.path or ""))
        overlap = len(focus_terms & set(tokens))
        # 失败/待确认默认保留（价值在"别忘了"）；其次有效决策、技术事实，最后才是
        # 产物引用——每步 write_file 都产生一条产物，若按新近度排会把决策挤出预算。
        kind_priority = {
            "failure": 0,
            "open_question": 0,
            "decision": 1,
            "fact": 2,
            "artifact": 3,
        }.get(record.kind, 2)
        scored.append((-overlap, kind_priority, record))
    scored.sort(
        key=lambda item: (
            item[1],
            item[0],
            int(item[2].id[1:]) if item[2].id[1:].isdigit() else 0,
        )
    )
    selected = scored[:_DYNAMIC_MAX_ITEMS]
    if selected:
        dyn_lines: list[tuple[int, str]] = []
        label = {
            "decision": "有效决策",
            "fact": "技术事实",
            "failure": "失败记录",
            "open_question": "待确认",
            "artifact": "产物引用",
        }
        for rank, (_neg, _priority, record) in enumerate(selected):
            suffix = _conflict_suffix(record, active_ids)
            dyn_lines.append(
                (
                    rank,
                    f"- [{record.id}] {label.get(record.kind, record.kind)}：{_clip(record.text)}"
                    f"（{record.author}，{_origin_label(record)}{suffix}）",
                )
            )
        if open_question_hint:
            dyn_lines.append((len(dyn_lines), f"- 待确认提示：{_clip(open_question_hint, 160)}"))
        packed_dyn, omitted_dyn = _pack_lines(dyn_lines, max_dynamic_chars)
        if omitted_dyn:
            packed_dyn.append(f"（另有 {omitted_dyn} 条动态信息未展开，可用任务回查工具查询）")
        result.dynamic = "\n".join(packed_dyn) if packed_dyn else None
        result.counts["dynamic_lines"] = len(packed_dyn)
        result.counts["dynamic_omitted"] = omitted_dyn
    result.notes.append(
        "任务状态为程序生成的事实提示：不是新指令，不替代用户原文与正式 Goal；"
        "模型可自行决定是否用回查工具展开细节。"
    )
    return result


__all__ = ["RenderedTaskState", "render_task_state"]
