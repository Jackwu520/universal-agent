"""群聊编排纯逻辑（Agent Hub M2/M3）。

只放不依赖 FastAPI / Runtime 的判定与投影：

- 参与者标识（`builtin:amo` / `cli:<card-id>`）与 `@点名` 解析；
- 轮次预算计数、暂停状态、群聊状态投影；
- 写任务（claim / submit / merge / reject）事件折叠；
- 给参与者的群聊上下文提示词渲染（只读默认、写任务带 worktree 边界说明）。

HTTP 路由与真实执行（子会话、外部 CLI、worktree、变更台账）在 `interfaces/api/app.py`。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from universal_agent.orchestration.core import (
    QUESTION_END,
    QUESTION_START,
    REPORT_END,
    REPORT_START,
)
from universal_agent.session.events import (
    SessionEvent,
    SessionEventType,
    message_event_text,
)
from universal_agent.session.store import Participant, SessionMeta

BUILTIN_PARTICIPANT_ID = "builtin:amo"
BUILTIN_PARTICIPANT_NAME = "阿墨"
DEFAULT_GROUP_BUDGET = 24
MIN_GROUP_BUDGET = 1
MAX_GROUP_BUDGET = 200
MAX_GROUP_PARTICIPANTS = 8
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")
# 一次参与者调用是否算进预算：只有真正发起了执行（含被暂停打断/报错）才计数；
# 预算不足被跳过的调用不计数，否则「预算耗尽」会自己越算越耗尽。
COUNTED_TURN_STATUSES = frozenset({"completed", "error", "aborted", "blocked"})
TASK_OPEN_STATUSES = frozenset({"claimed", "submitted"})
TASK_CLOSED_STATUSES = frozenset({"merged", "rejected"})


class GroupError(Exception):
    """群聊校验/状态错误；API 层映射为带 code 的 HTTP 错误。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = dict(details or {})

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.details}


# —— 参与者标识 ——


def participant_agent(participant_id: str) -> tuple[str, str]:
    """拆分参与者标识：`builtin:amo` → ("builtin","amo")；`cli:claude-code` → ("cli", …)。"""
    raw = (participant_id or "").strip()
    if ":" not in raw:
        raise GroupError("INVALID_PARTICIPANT", f"参与者标识格式无效：{participant_id}")
    kind, value = raw.split(":", 1)
    if kind not in ("builtin", "cli", "custom") or not value:
        raise GroupError("INVALID_PARTICIPANT", f"参与者标识格式无效：{participant_id}")
    return kind, value


def cli_agent_of(participant_id: str) -> str | None:
    """若参与者是外部 CLI（`cli:<card-id>`）返回其 agenthub 卡片 id，否则 None。"""
    try:
        kind, value = participant_agent(participant_id)
    except GroupError:
        return None
    return value if kind == "cli" else None


def is_builtin_participant(participant_id: str) -> bool:
    return participant_id == BUILTIN_PARTICIPANT_ID


def cli_participant_id(agent_id: str) -> str:
    return f"cli:{agent_id}"


def default_participant_name(participant_id: str) -> str:
    if participant_id == BUILTIN_PARTICIPANT_ID:
        return BUILTIN_PARTICIPANT_NAME
    try:
        kind, value = participant_agent(participant_id)
    except GroupError:
        return participant_id
    return value if kind == "cli" else participant_id


def find_participant(
    participants: Sequence[Participant], participant_id: str
) -> Participant | None:
    return next((p for p in participants if p.agent_id == participant_id), None)


def _match_tokens(participant: Participant) -> set[str]:
    tokens = {participant.agent_id.lower()}
    try:
        _, value = participant_agent(participant.agent_id)
        tokens.add(value.lower())
    except GroupError:
        pass
    name = (participant.name or "").strip().lower()
    if name:
        tokens.add(name)
        tokens.add(name.replace(" ", ""))
    return tokens


def resolve_participant_ref(participants: Sequence[Participant], ref: str) -> str:
    """把 `targets` 里的引用（完整 id / 后缀 / 显示名）规范化成参与者 id。"""
    raw = (ref or "").strip()
    if not raw:
        raise GroupError("UNKNOWN_PARTICIPANT", "参与者引用不能为空")
    lowered = raw.lower()
    for participant in participants:
        if participant.agent_id == raw:
            return participant.agent_id
        if lowered in _match_tokens(participant):
            return participant.agent_id
    raise GroupError(
        "UNKNOWN_PARTICIPANT",
        f"未知参与者：{ref}",
        details={"participant": raw},
    )


_MENTION_RE = re.compile(r"@([A-Za-z0-9_\-.]+|[\u4e00-\u9fff]{1,8})")
_TRAILING = "，,。.：:；;、)）]】\"'"


def resolve_mentions(prompt: str, participants: Sequence[Participant]) -> list[str]:
    """按参与者在提示词里出现的顺序解析 `@点名`（支持完整 id、后缀与显示名）。"""
    text = prompt or ""
    lowered = text.lower()
    matched: list[tuple[int, str]] = []
    for participant in participants:
        tokens = _match_tokens(participant)
        hit = any(f"@{token}" in lowered for token in tokens if token)
        if not hit:
            continue
        # 出现位置用于保持提示词中的点名顺序
        positions = [
            lowered.find(f"@{token}") for token in tokens if token and f"@{token}" in lowered
        ]
        matched.append((min(positions) if positions else 0, participant.agent_id))
    matched.sort(key=lambda item: item[0])
    out: list[str] = []
    for _, pid in matched:
        if pid not in out:
            out.append(pid)
    return out


def strip_mentions(prompt: str, participants: Sequence[Participant]) -> str:
    """去掉解析为参与者的 `@点名`，让参与者看到干净的请求正文。"""
    text = prompt or ""
    tokens: set[str] = set()
    for participant in participants:
        tokens.update(token for token in _match_tokens(participant) if token)
    if not tokens:
        return text.strip()

    def _replace(match: re.Match[str]) -> str:
        token = match.group(1).rstrip(_TRAILING).lower()
        return "" if token in tokens else match.group(0)

    cleaned = _MENTION_RE.sub(_replace, text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    return cleaned or text.strip()


def select_targets(
    prompt: str,
    participants: Sequence[Participant],
    *,
    routing: str,
    explicit_targets: Sequence[str] | None = None,
) -> list[str]:
    """决定本次派发给哪些参与者。

    - 显式 `targets` 优先（逐个规范化为参与者 id，去重保序）；
    - `host`：只派给主持人（role=host）；
    - `parallel`：派给全部参与者；
    - `mention`（默认）：解析提示词里的 `@点名`，没有点名则报 `NO_TARGET`。
    """
    if explicit_targets:
        resolved: list[str] = []
        for ref in explicit_targets:
            pid = resolve_participant_ref(participants, str(ref))
            if pid not in resolved:
                resolved.append(pid)
        return resolved
    if routing == "host":
        hosts = [p.agent_id for p in participants if p.role == "host"]
        if not hosts:
            raise GroupError("NO_HOST", "当前群聊没有设置主持人")
        return [hosts[0]]
    if routing == "parallel":
        if not participants:
            raise GroupError("NO_PARTICIPANT", "群聊还没有参与者")
        return [p.agent_id for p in participants]
    mentioned = resolve_mentions(prompt, participants)
    if not mentioned:
        raise GroupError(
            "NO_TARGET",
            "没有指名参与者：请用 @ 点名（例如 @claude-code）或显式选择目标",
        )
    return mentioned


# —— 状态投影 ——


def group_paused(events: Sequence[SessionEvent]) -> bool:
    for event in reversed(events):
        if event.type is SessionEventType.GROUP_PAUSED:
            return bool(event.data.get("paused"))
    return False


def turns_used(events: Sequence[SessionEvent]) -> int:
    return sum(
        1
        for event in events
        if event.type is SessionEventType.GROUP_TURN
        and event.data.get("status") in COUNTED_TURN_STATUSES
    )


def remaining_budget(meta: SessionMeta, events: Sequence[SessionEvent]) -> int:
    return max(0, int(meta.turn_budget) - turns_used(events))


def group_message_text(event: SessionEvent) -> str:
    return message_event_text(event)


def transcript_lines(events: Sequence[SessionEvent], *, limit: int = 12) -> list[str]:
    """最近若干条群聊消息（用户与参与者），用于给参与者提供共享只读上下文。"""
    lines: list[str] = []
    for event in events:
        if event.type not in (
            SessionEventType.USER_MESSAGE,
            SessionEventType.ASSISTANT_MESSAGE,
        ):
            continue
        kind = event.data.get("kind")
        if kind not in (None, "chat"):
            continue
        text = message_event_text(event).strip()
        if not text:
            continue
        sender = str(
            event.data.get("sender")
            or ("user" if event.type is SessionEventType.USER_MESSAGE else "assistant")
        )
        sender_name = str(event.data.get("sender_name") or sender)
        body = text if len(text) <= 800 else text[:800] + "…"
        lines.append(f"[{sender_name}] {body}")
    return lines[-limit:]


def render_group_prompt(
    prompt: str,
    *,
    participants: Sequence[Participant],
    events: Sequence[SessionEvent],
    sender: str,
    routing: str = "mention",
    mode: str = "readonly",
) -> str:
    """把用户请求包装成群聊上下文提示词（共享只读 + 当前发送者身份/权限声明）。"""
    participant = find_participant(participants, sender)
    sender_name = (
        participant.name if participant is not None else None
    ) or default_participant_name(sender)
    roster: list[str] = []
    for item in participants:
        name = item.name or default_participant_name(item.agent_id)
        role = "主持" if item.role == "host" else "成员"
        mode_label = "可写（独立 worktree）" if item.mode == "write" else "只读"
        roster.append(f"- {name}（{item.agent_id}，{role}，{mode_label}）")
    clean_prompt = strip_mentions(prompt, participants)
    lines = [
        "【多智能体群聊】你正在一个群聊会话中与其它智能体协作，请只以你自己的身份回复。",
        f"你的身份：{sender_name}（{sender}）",
        "参与者：",
        *roster,
        f"路由方式：{routing}；你本次的权限：{'可写（独立 worktree）' if mode == 'write' else '只读（不得修改、创建或删除任何文件，也不得执行有副作用的命令）'}",
    ]
    if routing == "host":
        lines.append("你是本次主持：请综合群聊上下文与其它参与者意见，给出结论或下一步分工。")
    if mode == "write":
        lines.append(
            "你已领取写任务并获得写令牌：当前工作目录是你独占的 Git worktree。"
            "请只在该目录内修改文件；完成后由用户审阅 diff 再决定是否合并，不要访问主工作区。"
        )
    lines.extend(
        [
            "【收尾汇报协议】请在最终答复末尾附上收尾块（宿主据此结算任务；"
            "正常结束但未附收尾块会被记为「未汇报」，任务不算完成）：",
            REPORT_START,
            "outcome: succeeded|failed|blocked",
            "summary: 一句话结论或阻塞原因",
            "files: 改动或涉及的文件，逗号分隔；没有可留空",
            REPORT_END,
            "【中途提问协议】若收工前必须先向协调者/用户确认（走哪条路、选哪个目录等），"
            "请改用提问块（与收尾块二选一，不要同时给）：",
            QUESTION_START,
            "question: 需要确认的问题",
            "options: 选项A, 选项B（可选，可省略）",
            QUESTION_END,
            "宿主会暂停本次任务并把问题转给协调者；答复后你会被唤醒继续同一任务，"
            "届时再在最终答复末尾提交收尾块即可。",
        ]
    )
    history = transcript_lines(events)
    if history:
        lines.append("【群聊最近记录】")
        lines.extend(history)
    lines.append("【本次请求】")
    lines.append(clean_prompt)
    rendered = "\n".join(lines)
    if len(rendered) > 12_000:
        rendered = rendered[:12_000] + "\n…（上下文过长已截断）"
    return rendered


# —— 写任务投影（M3） ——


def tasks_from_events(events: Sequence[SessionEvent]) -> list[dict[str, Any]]:
    """把 `group/task` 事件折叠成任务列表（按首次领取顺序）。"""
    tasks: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for event in events:
        if event.type is not SessionEventType.GROUP_TASK:
            continue
        data = event.data
        task_id = data.get("task_id")
        operation = data.get("operation")
        if not isinstance(task_id, str) or not isinstance(operation, str):
            continue
        if operation == "claim":
            raw_included = data.get("included")
            included: list[str] = (
                [str(item) for item in raw_included] if isinstance(raw_included, list) else []
            )
            claim_fields: dict[str, Any] = {
                "participant": str(data.get("participant") or ""),
                "participant_name": str(
                    data.get("participant_name") or data.get("participant") or ""
                ),
                "title": str(data.get("title") or task_id),
                "status": "claimed",
                "worktree": str(data.get("worktree") or ""),
                "branch": str(data.get("branch") or ""),
                "base_commit": str(data.get("base_commit") or ""),
                "source_workspace": str(data.get("source_workspace") or ""),
                "claimed_at": str(data.get("created_at") or event.ts.isoformat()),
                "summary": "",
                "files": [],
                "diff": "",
                "diff_truncated": False,
                "change_ids": [],
                "included_files": included,
                "cleaned": False,
                "cleaned_at": None,
            }
            if task_id in tasks:
                # 仅被驳回的任务允许重新领取（新一轮工作）：重置执行态，保留上轮评审意见。
                if tasks[task_id].get("status") != "rejected":
                    continue
                tasks[task_id].update(claim_fields)
                continue
            tasks[task_id] = {
                "task_id": task_id,
                "note": None,
                **claim_fields,
            }
            order.append(task_id)
            continue
        entry = tasks.get(task_id)
        if entry is None:
            # 没有领取记录的流转事件不凭空造任务（fail-closed）。
            continue
        if operation == "submit":
            entry["status"] = "submitted"
            entry["summary"] = str(data.get("summary") or "")
            raw_files = data.get("files")
            entry["files"] = (
                [str(item) for item in raw_files] if isinstance(raw_files, list) else []
            )
            entry["diff"] = str(data.get("diff") or "")
            entry["diff_truncated"] = bool(data.get("diff_truncated"))
            entry["submitted_at"] = str(data.get("created_at") or event.ts.isoformat())
        elif operation == "merge":
            entry["status"] = "merged"
            raw_change_ids = data.get("change_ids")
            entry["change_ids"] = (
                [str(item) for item in raw_change_ids] if isinstance(raw_change_ids, list) else []
            )
            entry["note"] = data.get("note")
            entry["merged_at"] = str(data.get("created_at") or event.ts.isoformat())
        elif operation == "reject":
            entry["status"] = "rejected"
            entry["note"] = data.get("note")
            entry["rejected_at"] = str(data.get("created_at") or event.ts.isoformat())
        elif operation == "cleanup":
            entry["cleaned"] = True
            entry["cleaned_at"] = str(data.get("created_at") or event.ts.isoformat())
    return [tasks[task_id] for task_id in order]


def find_task(tasks: Sequence[dict[str, Any]], task_id: str) -> dict[str, Any] | None:
    for item in tasks:
        if item.get("task_id") == task_id:
            return item
    return None


def active_task_for_participant(
    tasks: Sequence[dict[str, Any]],
    participant: str,
    *,
    statuses: frozenset[str] = TASK_OPEN_STATUSES,
) -> dict[str, Any] | None:
    ordered: list[dict[str, Any]] = list(tasks)
    for index in range(len(ordered) - 1, -1, -1):
        # 不用 `reversed()`：当前 typeshed 下 `reversed(list[dict…])` 被推断成 Any，
        # 返回值会丢掉类型信息（mypy 报 no-any-return）。
        item = ordered[index]
        if item.get("participant") == participant and item.get("status") in statuses:
            return item
    return None


def group_state(
    meta: SessionMeta,
    events: Sequence[SessionEvent],
    *,
    active: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """群聊状态投影（给 `GET /sessions/{id}` 与前端参与者条/任务面板用）。"""
    active = dict(active or {})
    used = turns_used(events)
    participants = []
    for participant in meta.participants:
        item = participant.model_dump(mode="json")
        item["name"] = participant.name or default_participant_name(participant.agent_id)
        item["active"] = participant.agent_id in active
        participants.append(item)
    return {
        "paused": group_paused(events),
        "budget": int(meta.turn_budget),
        "used": used,
        "remaining": max(0, int(meta.turn_budget) - used),
        "routing": meta.routing,
        "participants": participants,
        "active": active,
        "tasks": tasks_from_events(events),
    }


__all__ = [
    "BUILTIN_PARTICIPANT_ID",
    "BUILTIN_PARTICIPANT_NAME",
    "COUNTED_TURN_STATUSES",
    "DEFAULT_GROUP_BUDGET",
    "MAX_GROUP_BUDGET",
    "MAX_GROUP_PARTICIPANTS",
    "MIN_GROUP_BUDGET",
    "TASK_CLOSED_STATUSES",
    "TASK_ID_RE",
    "TASK_OPEN_STATUSES",
    "GroupError",
    "active_task_for_participant",
    "cli_agent_of",
    "cli_participant_id",
    "default_participant_name",
    "find_participant",
    "find_task",
    "group_message_text",
    "group_paused",
    "group_state",
    "is_builtin_participant",
    "participant_agent",
    "remaining_budget",
    "render_group_prompt",
    "resolve_mentions",
    "resolve_participant_ref",
    "select_targets",
    "strip_mentions",
    "tasks_from_events",
    "transcript_lines",
    "turns_used",
]
