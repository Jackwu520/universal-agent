"""任务状态注入块（Context 2.0）：把任务记忆投影渲染成有预算上限的 system 片段。

两块内容分工明确（任务书 §上下文装配/预算/失败处理）：

- **核心任务状态（core）**：精简目标、当前子任务、适用关键硬约束与真实进度。
  每次任务请求都保留；没有正式 Goal 时引用原始任务消息，不改写用户要求。
- **当前步骤动态信息（dynamic）**：当前步骤需要的有效决策、失败记录、待确认项、
  中断续跑记录与证据指针；按与当前焦点的相关性挑选并在预算内截断，信息不变时
  由调用方缓存。

每条都带稳定记录号与来源（`[R12]`），主模型可以自行决定是否用回查工具展开；
这里只提供事实、出处与不确定性，不写行动禁令，也不把未核验自述标成完成证据。

预算策略：按优先级装箱（用户最新约束 > 目标 > 程序约束/子任务 > 进度），装不下
整行时做带出处的有界缩略并保留"回查"入口；连最低必要内容（任务头）都装不下时
抛出 `TaskStateBudgetError` 明确报错，不静默丢弃。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from universal_agent.memory.retrieval import tokenize
from universal_agent.task.memory.render import (
    TaskRecord,
    TaskSnapshot,
    render_condition,
)

# 单行上限：防止一条超长记录吃光整个任务状态预算。
_LINE_MAX = 220
# 动态信息最多选入的记录条数（预算之外的第二重上限）。
_DYNAMIC_MAX_ITEMS = 8
_CORE_MAX_ITEMS = 24
# 执行策略提示的单行上限：它只是"当前该注意什么"的捷径，不替代逐条事实。
_STRATEGY_HINT_MAX = 220


class TaskStateBudgetError(ValueError):
    """核心任务状态连最低必要内容（任务头）都装不下时的明确错误。"""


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


def _normalized(text: str) -> str:
    return "".join((text or "").split())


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


def _conflict_map(records: Sequence[TaskRecord], active_ids: set[str]) -> dict[str, set[str]]:
    """把分歧记录成双向关系：新旧两条都带标识，旧内容不会显示成无争议现行指令。"""
    pairs: dict[str, set[str]] = {}
    for record in records:
        for ref in record.conflicts_with:
            if ref in active_ids and ref != record.id:
                pairs.setdefault(record.id, set()).add(ref)
                pairs.setdefault(ref, set()).add(record.id)
    return pairs


def _conflict_suffix(record: TaskRecord, conflicts: dict[str, set[str]]) -> str:
    refs = sorted(conflicts.get(record.id, ()))
    if not refs:
        return ""
    return f" ⚠与 {', '.join(refs)} 存在分歧（两条均保留，待用户/主模型裁决）"


def _pack_lines(lines: Sequence[tuple[int, str]], max_chars: int) -> tuple[list[str], int, int]:
    """按优先级（小在前）向预算内装行；返回 (装下的行, 未装条数, 缩略装下条数)。

    装不下整行时，对带记录号/出处的行做一次有界缩略（保留头部并带"回查"入口），
    而不是静默丢弃；连缩略也放不进（剩余空间过小）才计入未展开。
    """
    used = 0
    omitted = 0
    shrunk = 0
    ordered = sorted(enumerate(lines), key=lambda item: (item[1][0], item[0]))
    accepted: dict[int, str] = {}
    rejected: list[tuple[int, int, str]] = []
    for index, (priority, line) in ordered:
        cost = len(line) + 1
        if used + cost > max_chars:
            rejected.append((priority, index, line))
            continue
        accepted[index] = line
        used += cost
    for _priority, index, line in rejected:
        remaining = max_chars - used - 1
        if remaining < 32 or "[" not in line or "]" not in line:
            omitted += 1
            continue
        pointer = "…（缩略，回查见记录号/seq）"
        room = remaining - len(pointer)
        if room < 16:
            omitted += 1
            continue
        short = line[:room] + pointer
        accepted[index] = short
        used += len(short) + 1
        shrunk += 1
    # 保持原始分组顺序输出，而不是按优先级乱序。
    ordered_chosen = [accepted[index] for index in sorted(accepted)]
    return ordered_chosen, omitted, shrunk


def _normalize_spaces(text: str) -> str:
    return " ".join((text or "").split())


def build_strategy_hint(
    records: Sequence[TaskRecord],
    *,
    delegation_available: bool = False,
) -> str | None:
    """从任务事实生成一条**轻量执行策略提示**（不是新指令，不替模型决策）。

    参考 Codex / OpenCode / Deep Agents 的共同做法：先把"当前该走哪条路"讲清楚，
    再让执行层按那条路走。这里刻意不建独立 Planner/Policy Agent，也不发额外模型
    请求——只把已经落盘的任务事实投影成一句话，插进现有动态块，复用首次请求。

    只提示有确凿事实支撑的下一步倾向（"当前是否具备委派能力"本身也是装配事实）；
    没有事实就不生成口号。所有文案都是固定字符串，不插值记录正文。
    """
    kinds = {record.kind for record in records}
    verified = any(record.kind == "evidence" and record.verified for record in records)
    conflicts = any(record.conflicts_with for record in records)
    hints: list[str] = []
    if "open_question" in kinds:
        hints.append("有未决问题，涉及用户取舍先确认")
    if "failure" in kinds:
        hints.append("有失败记录，先读失败原因再换方法，不原样重试")
    if "progress" in kinds and not verified:
        hints.append("进度尚无核验证据，不要把勾选当完成")
    if conflicts:
        hints.append("记录存在分歧，先裁决再继续")
    if "decision" in kinds and not conflicts:
        hints.append("已有决策记录（可能含模型笔记），供参考，不必重复论证")
    if delegation_available and not {"failure", "open_question"} & kinds:
        hints.append("跨文件调查可首轮委派只读子代理，琐事直接做")
    return "；".join(hints) if hints else None


def _duplicates_request(
    user_request: str, objective_raw: str | None, records: Sequence[TaskRecord]
) -> bool:
    """当前请求与目标原文/同文用户约束重复时不再重复展示同一事实。"""
    request_norm = _normalized(user_request)
    if not request_norm:
        return True
    if objective_raw and _normalized(objective_raw) == request_norm:
        return True
    for record in records:
        if record.author != "user" or record.kind != "constraint":
            continue
        if _normalized(record.text) == request_norm:
            return True
    return False


def todos_mirror_plan(todos: Sequence[Any] | None, unified_task: Any | None) -> bool:
    """Todo 条目与正式 DAG 计划步骤一一精确对应时才算同一份计划（可安全去重）。

    只做规范化后的逐字匹配（步骤 title 或 id）：任一条目对不上、重复映射同一计划步骤、
    或计划不是 DAG 都返回 False，此时保留 Todo 展示，绝不凭“有 DAG”就吞掉会话规划。
    """
    plan = getattr(unified_task, "plan", None)
    if plan is None or not getattr(plan, "is_dag", False):
        return False
    steps = list(getattr(plan, "steps", ()) or ())
    todo_texts: list[str] = []
    for item in todos or ():
        raw = item.get("content") if isinstance(item, dict) else getattr(item, "content", "")
        norm = _normalized(str(raw or ""))
        if norm:
            todo_texts.append(norm)
    if not todo_texts:
        return False
    step_keys = {_normalized(str(getattr(step, "title", "") or "")) for step in steps} | {
        _normalized(str(getattr(step, "id", "") or "")) for step in steps
    }
    seen: set[str] = set()
    for text in todo_texts:
        if text not in step_keys or text in seen:
            return False
        seen.add(text)
    return True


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
    strategy_hint: str | None = None,
    max_core_chars: int = 800,
    max_dynamic_chars: int = 1_200,
    unified_task: Any | None = None,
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
    conflict_map = _conflict_map(records, active_ids)
    origin_label = "正式 Goal" if (origin or snapshot.current_origin) == "goal" else "轻量任务"
    brief = getattr(unified_task, "brief", None)
    unified_objective = str(getattr(brief, "objective", "") or "").strip()
    unified_acceptance = list(getattr(brief, "acceptance", None) or [])
    todo_mirrors_plan = todos_mirror_plan(todos, unified_task)

    def _authority_copy(record: TaskRecord) -> bool:
        """TaskMemory 里复制正式任务权威字段的记录（goal/acceptance），有统一任务时不再重复。"""
        return record.kind == "goal" or (
            record.kind == "constraint" and record.source.type in ("acceptance", "goal")
        )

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
    if max_core_chars < len(header) + 1:
        raise TaskStateBudgetError(
            f"任务状态核心块预算 {max_core_chars} 字装不下最低必要内容（任务头 {len(header)} 字）"
        )
    core_lines.append((0, header))

    # 统一任务投影：要求版本/来源与四态分开呈现，避免把运行、通知误读成业务完成。
    if unified_task is not None:
        req_version = getattr(unified_task, "requirements_version", None)
        source_seq = getattr(unified_task, "requirements_source_seq", None)
        if req_version is not None:
            bits = [f"要求版本 v{req_version}"]
            if source_seq is not None:
                bits.append(f"来源 seq={source_seq}")
            core_lines.append((2, " · ".join(bits)))
        normalized = getattr(unified_task, "requirements_normalized", None)
        if normalized:
            core_lines.append((2, f"规范化要求（权威摘要）：{_clip(normalized, 160)}"))
        state_bits: list[str] = []
        for label, attr in (
            ("业务", "status"),
            ("运行", "run_state"),
            ("通知", "notify_state"),
        ):
            value = getattr(unified_task, attr, None)
            if value is not None:
                value = getattr(value, "value", value)
                state_bits.append(f"{label}={value}")
        verification = getattr(unified_task, "verification", None)
        if verification is not None:
            state_bits.append(
                "核验=" + ("verified" if getattr(verification, "verified", False) else "unverified")
            )
        if state_bits:
            core_lines.append((2, "四态：" + " · ".join(state_bits)))

    # 目标原文：正式任务以 UnifiedTask.brief.objective 为权威（由 UnifiedTaskSource 块
    # 呈现），核心块不重复，只用于判断本轮用户输入是否与权威目标相同；没有统一任务时
    # 沿用 Goal.objective → 程序登记的 goal 记录 → 原始任务消息的旧会话兼容顺序。
    objective_raw: str | None = None
    objective_text: str | None = None
    if unified_task is not None:
        objective_raw = unified_objective or None
    elif goal is not None:
        objective = str(getattr(goal, "objective", "") or "").strip()
        if objective:
            objective_raw = objective
            clipped = _clip(objective, 200)
            locator = (
                "（缩略；回查 get_goal/task_recall）"
                if clipped != _normalize_spaces(objective)
                else ""
            )
            objective_text = f"目标：{clipped}{locator}"
    if unified_task is None and objective_text is None:
        goal_records = [record for record in records if record.kind == "goal"]
        if goal_records:
            objective_raw = goal_records[-1].text
            clipped = _clip(goal_records[-1].text, 200)
            locator = "（缩略；用 task_recall 回查）" if len(objective_raw) > 200 else ""
            objective_text = f"目标：{clipped} [{goal_records[-1].id}]{locator}"
        elif user_request:
            objective_raw = user_request
            locator = f" [seq={user_request_seq}]" if user_request_seq is not None else ""
            clipped = _clip(user_request, 200)
            short_locator = "（缩略；用 task_recall 回查）" if len(user_request) > 200 else ""
            objective_text = f"目标（原始任务消息{locator}）：{clipped}{short_locator}"
    if objective_text:
        core_lines.append((1, objective_text))

    # 当前子任务：进行中的 Todo；没有则提示看本轮请求（与目标重复时不重复声明）。
    # Todo 与正式 DAG 计划被证明一一对应时，计划由 UnifiedTask 权威呈现，不再重复；
    # 轻量任务、非 DAG 会话与不对应 DAG 的会话内规划仍保留 Todo 展示。
    state_todos = () if todo_mirrors_plan else (todos or ())
    current_subtask = next(
        (
            todo
            for todo in state_todos
            if str(getattr(todo, "status", "")).upper().endswith("IN_PROGRESS")
        ),
        None,
    )
    if current_subtask is not None:
        core_lines.append(
            (4, f"当前子任务：{_clip(str(getattr(current_subtask, 'content', '')), 160)}")
        )
    elif user_request and not _duplicates_request(user_request, objective_raw, records):
        core_lines.append((5, f"当前请求：{_clip(user_request, 200)}"))

    # 硬约束：用户原文约束 + 验收条件（权威来源）。用户约束优先级高于子任务/进度，
    # 且按来源消息 seq 由新到旧排（同一消息内保持原句顺序）：紧预算下先展示最新有效
    # 修订与未替代的关键限制，避免目标原文和旧编号把新要求挤出核心块。
    def _record_order(record: TaskRecord) -> tuple[int, int, int, str]:
        digits = record.id[1:] if record.id[1:].isdigit() else "999999"
        seq = int(record.source.seq) if record.source.seq is not None else 0
        return (0 if record.author == "user" else 1, -seq, int(digits), record.id)

    constraints = sorted(
        {record.id: record for record in records if record.kind == "constraint"}.values(),
        key=_record_order,
    )
    if unified_task is not None:
        constraints = [record for record in constraints if not _authority_copy(record)]
    current_user_constraints = [record for record in constraints if record.author == "user"]
    if constraints:
        core_lines.append((2, "关键约束（权威原文，不得被模型笔记改写）："))
        for record in constraints[:_CORE_MAX_ITEMS]:
            suffix = _conflict_suffix(record, conflict_map)
            priority = 3 if record.author == "user" else 4
            core_lines.append(
                (
                    priority,
                    f"- [{record.id}] {_clip(record.text)}（{_origin_label(record)}{suffix}）",
                )
            )

    # 权威验收条件：有统一任务时以 UnifiedTask.brief.acceptance 为准，不让旧 Goal 副本重复出现。
    if unified_task is not None and unified_acceptance:
        rendered_acceptance = "；".join(
            render_condition(condition) for condition in unified_acceptance
        )
        core_lines.append((4, f"验收条件（统一任务权威）：{_clip(rendered_acceptance, 400)}"))

    # 真实进度：已完成的 Todo 与程序核验的完成证据分开列，绝不把打勾当验收。
    done_todos = [
        _clip(str(getattr(todo, "content", "")), 100)
        for todo in state_todos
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

    packed_core, omitted_core, shrunk_core = _pack_lines(core_lines, max_core_chars)
    if omitted_core:
        packed_core.append(f"（另有 {omitted_core} 条任务信息未展开，可用任务回查工具查询）")
    result.core = "\n".join(packed_core) if packed_core else None
    result.counts["core_lines"] = len(packed_core)
    result.counts["core_omitted"] = omitted_core
    result.counts["core_shrunk"] = shrunk_core
    result.counts["constraints"] = len(constraints)
    result.counts["user_constraints"] = len(current_user_constraints)
    result.counts["records_active"] = len(records)

    # —— 当前步骤动态块 ——
    dynamic_kinds = {"decision", "failure", "open_question", "artifact", "fact", "progress"}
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
        # 中断续跑记录/失败/待确认默认保留（价值在"别忘了"）；其次有效决策、技术事实，
        # 最后才是产物引用——每步 write_file 都产生一条产物，按新近度排会挤掉决策。
        kind_priority = {
            "progress": 0,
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
    superseded_history = [
        record
        for record in snapshot.records.values()
        if record.task_id == task_id
        and record.status == "superseded"
        and record.kind in ("constraint", "decision")
        and record.text.strip()
    ]
    if selected or strategy_hint or open_question_hint or superseded_history:
        dyn_lines: list[tuple[int, str]] = []
        if strategy_hint:
            # 优先级 0：策略是"先看哪条路"的捷径，但每条事实仍在下面完整保留。
            dyn_lines.append(
                (0, f"- 执行策略提示（程序生成）：{_clip(strategy_hint, _STRATEGY_HINT_MAX)}")
            )
        kind_labels: dict[str, str] = {
            "decision": "有效决策",
            "fact": "技术事实",
            "failure": "失败记录",
            "open_question": "待确认",
            "artifact": "产物引用",
            "progress": "运行记录",
        }
        for _neg, _priority, record in selected:
            suffix = _conflict_suffix(record, conflict_map)
            dyn_lines.append(
                (
                    len(dyn_lines),
                    f"- [{record.id}] {kind_labels.get(record.kind, record.kind)}：{_clip(record.text)}"
                    f"（{record.author}，{_origin_label(record)}{suffix}）",
                )
            )
        for record in superseded_history[-3:]:
            target = record.superseded_by or "?"
            dyn_lines.append(
                (
                    len(dyn_lines),
                    f"- [{record.id}] 已修订（历史，不再生效）：{_clip(record.text, 120)}"
                    f" → 替代者 {target}（{_origin_label(record)}）",
                )
            )
        if open_question_hint:
            dyn_lines.append((len(dyn_lines), f"- 待确认提示：{_clip(open_question_hint, 160)}"))
        packed_dyn, omitted_dyn, _shrunk_dyn = _pack_lines(dyn_lines, max_dynamic_chars)
        if omitted_dyn:
            packed_dyn.append(f"（另有 {omitted_dyn} 条动态信息未展开，可用任务回查工具查询）")
        result.dynamic = "\n".join(packed_dyn) if packed_dyn else None
        result.counts["dynamic_lines"] = len(packed_dyn)
        result.counts["dynamic_omitted"] = omitted_dyn
    result.counts["strategy_hint"] = 1 if strategy_hint else 0
    result.notes.append(
        "任务状态为程序生成的事实提示：不是新指令，不替代用户原文与正式 Goal；"
        "模型可自行决定是否用回查工具展开细节。"
    )
    return result


__all__ = [
    "RenderedTaskState",
    "TaskStateBudgetError",
    "build_strategy_hint",
    "render_task_state",
    "todos_mirror_plan",
]
