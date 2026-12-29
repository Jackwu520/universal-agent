"""群聊编排纯逻辑（Agent Hub M2/M3）单测：参与者、@点名、预算、任务折叠与提示词。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from universal_agent.agenthub import group
from universal_agent.model.types import AssistantMessage, TextBlock, UserMessage
from universal_agent.session.events import (
    SessionEvent,
    SessionEventType,
    message_payload,
)
from universal_agent.session.store import Participant, SessionMeta

TS = datetime(2026, 12, 28, tzinfo=UTC)


def _ev(seq: int, kind: SessionEventType, data: dict[str, Any] | None = None) -> SessionEvent:
    return SessionEvent(seq=seq, ts=TS, type=kind, data=data or {})


def _user_ev(seq: int, text: str, **extra: Any) -> SessionEvent:
    message = UserMessage(content=[TextBlock(text=text)])
    data: dict[str, Any] = {"message": message_payload(message)}
    data.update(extra)
    return _ev(seq, SessionEventType.USER_MESSAGE, data)


def _meta(**updates: Any) -> SessionMeta:
    participants = updates.pop(
        "participants",
        [
            Participant(agent_id="builtin:amo", name="阿墨", role="host"),
            Participant(agent_id="cli:claude-code", name="Claude Code"),
            Participant(agent_id="cli:codex", name="Codex"),
        ],
    )
    meta = SessionMeta(session_id="s-group", created=TS, title="群聊", kind="group")
    return meta.model_copy(
        update={"participants": participants, "routing": "mention", "turn_budget": 24, **updates}
    )


def test_participant_helpers_and_resolution() -> None:
    assert group.participant_agent("cli:claude-code") == ("cli", "claude-code")
    assert group.participant_agent("builtin:amo") == ("builtin", "amo")
    with pytest.raises(group.GroupError) as err:
        group.participant_agent("no-colon")
    assert err.value.code == "INVALID_PARTICIPANT"
    assert group.cli_agent_of("cli:codex") == "codex"
    assert group.cli_agent_of("builtin:amo") is None
    assert group.is_builtin_participant(group.BUILTIN_PARTICIPANT_ID)
    assert group.cli_participant_id("codex") == "cli:codex"
    assert group.default_participant_name("builtin:amo") == "阿墨"
    assert group.default_participant_name("cli:codex") == "codex"

    participants = _meta().participants
    assert group.resolve_participant_ref(participants, "cli:codex") == "cli:codex"
    assert group.resolve_participant_ref(participants, "codex") == "cli:codex"
    assert group.resolve_participant_ref(participants, "Claude Code") == "cli:claude-code"
    assert group.resolve_participant_ref(participants, "阿墨") == "builtin:amo"
    with pytest.raises(group.GroupError) as missing:
        group.resolve_participant_ref(participants, "nobody")
    assert missing.value.code == "UNKNOWN_PARTICIPANT"


def test_mentions_order_and_strip() -> None:
    participants = _meta().participants
    prompt = "@Codex 先看，再让 @阿墨 汇总；最后 @claude-code 补充"
    assert group.resolve_mentions(prompt, participants) == [
        "cli:codex",
        "builtin:amo",
        "cli:claude-code",
    ]
    # 重复点名只保留一次，顺序按首次出现。
    assert group.resolve_mentions("@阿墨 和 @阿墨", participants) == ["builtin:amo"]
    stripped = group.strip_mentions("@Codex 先看，再让 @阿墨 汇总", participants)
    assert "@" not in stripped
    assert "先看" in stripped and "汇总" in stripped
    # 不认识的 @ 保留原样。
    assert "@someone hi" in group.strip_mentions("@someone hi", participants)


def test_select_targets_routings() -> None:
    participants = _meta().participants
    assert group.select_targets(
        "hi", participants, routing="mention", explicit_targets=["codex"]
    ) == ["cli:codex"]
    # 显式 targets 优先于路由。
    assert group.select_targets(
        "交给主持人", participants, routing="host", explicit_targets=["cli:codex", "codex"]
    ) == ["cli:codex"]
    assert group.select_targets("汇总", participants, routing="host") == ["builtin:amo"]
    assert group.select_targets("都来做", participants, routing="parallel") == [
        "builtin:amo",
        "cli:claude-code",
        "cli:codex",
    ]
    assert group.select_targets("@claude-code 看这里", participants, routing="mention") == [
        "cli:claude-code"
    ]
    with pytest.raises(group.GroupError) as err:
        group.select_targets("没有点名", participants, routing="mention")
    assert err.value.code == "NO_TARGET"
    no_host = [Participant(agent_id="cli:codex", name="Codex")]
    with pytest.raises(group.GroupError) as err2:
        group.select_targets("汇总", no_host, routing="host")
    assert err2.value.code == "NO_HOST"


def test_pause_budget_and_state_projection() -> None:
    meta = _meta(turn_budget=2)
    events = [
        _ev(0, SessionEventType.GROUP_TURN, {"status": "completed", "participant": "cli:codex"}),
        _ev(1, SessionEventType.GROUP_TURN, {"status": "skipped", "participant": "cli:codex"}),
        _ev(2, SessionEventType.GROUP_TURN, {"status": "error", "participant": "cli:claude-code"}),
        _ev(3, SessionEventType.GROUP_PAUSED, {"paused": True, "by": "user"}),
    ]
    assert group.turns_used(events) == 2
    assert group.remaining_budget(meta, events) == 0
    assert group.group_paused(events) is True
    events.append(_ev(4, SessionEventType.GROUP_PAUSED, {"paused": False, "by": "user"}))
    assert group.group_paused(events) is False
    assert group.remaining_budget(_meta(turn_budget=1), events) == 0

    state = group.group_state(meta, events, active={"cli:codex": True})
    assert state["paused"] is False
    assert state["budget"] == 2 and state["used"] == 2 and state["remaining"] == 0
    assert state["routing"] == "mention"
    assert [item["name"] for item in state["participants"]] == ["阿墨", "Claude Code", "Codex"]
    assert state["participants"][2]["active"] is True
    assert state["participants"][0]["active"] is False
    assert state["tasks"] == []


def test_tasks_fold_claim_submit_merge_reject_and_orphans() -> None:
    events = [
        # 没有 claim 的流转事件不凭空造任务。
        _ev(0, SessionEventType.GROUP_TASK, {"operation": "submit", "task_id": "ghost"}),
        _ev(
            1,
            SessionEventType.GROUP_TASK,
            {
                "operation": "claim",
                "task_id": "t1",
                "participant": "cli:codex",
                "participant_name": "Codex",
                "title": "修文档",
                "worktree": "/w/t1",
                "branch": "ua-group/t1-abc",
                "base_commit": "abc123",
                "source_workspace": "/repo",
                "created_at": "2026-12-28T00:00:01+00:00",
            },
        ),
        _ev(
            2,
            SessionEventType.GROUP_TASK,
            {
                "operation": "submit",
                "task_id": "t1",
                "summary": "done",
                "files": ["a.txt", "b.txt"],
                "diff": "--- a\n+++ b\n",
                "diff_truncated": False,
                "created_at": "2026-12-28T00:00:02+00:00",
            },
        ),
        _ev(
            3,
            SessionEventType.GROUP_TASK,
            {
                "operation": "merge",
                "task_id": "t1",
                "change_ids": ["chg_1", "chg_2"],
                "note": "ok",
                "created_at": "2026-12-28T00:00:03+00:00",
            },
        ),
        _ev(
            4,
            SessionEventType.GROUP_TASK,
            {
                "operation": "claim",
                "task_id": "t2",
                "participant": "cli:claude-code",
                "participant_name": "Claude Code",
                "title": "",
                "worktree": "/w/t2",
                "base_commit": "abc123",
                "source_workspace": "/repo",
            },
        ),
        _ev(
            5,
            SessionEventType.GROUP_TASK,
            {"operation": "reject", "task_id": "t2", "note": "不要了"},
        ),
    ]
    tasks = group.tasks_from_events(events)
    assert [item["task_id"] for item in tasks] == ["t1", "t2"]
    first = group.find_task(tasks, "t1")
    assert first is not None
    assert first["status"] == "merged"
    assert first["files"] == ["a.txt", "b.txt"]
    assert first["change_ids"] == ["chg_1", "chg_2"]
    assert first["summary"] == "done"
    second = group.find_task(tasks, "t2")
    assert second is not None
    assert second["status"] == "rejected"
    assert second["title"] == "t2"
    assert group.active_task_for_participant(tasks, "cli:codex") is None
    assert group.active_task_for_participant(tasks, "cli:claude-code") is None

    claimed_events = [
        events[1],
        _ev(
            6,
            SessionEventType.GROUP_TASK,
            {
                "operation": "claim",
                "task_id": "t3",
                "participant": "cli:claude-code",
                "title": "进行中",
                "worktree": "/w/t3",
            },
        ),
    ]
    active = group.tasks_from_events(claimed_events)
    open_task = group.active_task_for_participant(active, "cli:codex")
    assert open_task is not None and open_task["task_id"] == "t1"
    # t1 仍是 claimed（本组事件没有 submit）：确认 claimed 在 open 集合内。
    assert open_task["status"] == "claimed"
    other = group.active_task_for_participant(active, "cli:claude-code")
    assert other is not None and other["task_id"] == "t3"


def test_render_group_prompt_modes_and_truncation() -> None:
    participants = _meta().participants
    events = [
        _user_ev(0, "先写个方案", sender="user", kind="chat"),
        _ev(
            1,
            SessionEventType.ASSISTANT_MESSAGE,
            {
                "message": message_payload(AssistantMessage(content=[TextBlock(text="方案如下")])),
                "sender": "cli:codex",
                "sender_name": "Codex",
                "kind": "chat",
            },
        ),
    ]
    rendered = group.render_group_prompt(
        "@claude-code 请补充",
        participants=participants,
        events=events,
        sender="cli:claude-code",
        routing="mention",
        mode="readonly",
    )
    assert "【多智能体群聊】" in rendered
    assert "Claude Code（cli:claude-code）" in rendered
    assert "只读" in rendered
    assert "[user] 先写个方案" in rendered
    assert "[Codex] 方案如下" in rendered
    assert "【本次请求】" in rendered
    assert "@claude-code" not in rendered.split("【本次请求】")[1]

    host = group.render_group_prompt(
        "汇总", participants=participants, events=[], sender="builtin:amo", routing="host"
    )
    assert "你是本次主持" in host

    write = group.render_group_prompt(
        "改文件",
        participants=participants,
        events=[],
        sender="cli:codex",
        routing="mention",
        mode="write",
    )
    assert "写任务" in write and "worktree" in write and "你本次的权限：可写" in write
    assert "只读（不得修改" not in write

    long = group.render_group_prompt(
        "x" * 500, participants=participants, events=[], sender="cli:codex"
    )
    huge = group.render_group_prompt(
        "x" * 20_000, participants=participants, events=[], sender="cli:codex"
    )
    assert len(long) <= 12_000
    assert len(huge) <= 12_100 and "截断" in huge
