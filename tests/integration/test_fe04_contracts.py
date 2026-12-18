"""FE-04 产品接口层纯函数契约：脱敏、事件白名单、审批元信息门控、通知历史。

这些是"界面能信得过后端输出"的底层保证，不依赖具体 HTTP 装配，单独钉死。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi import HTTPException

from universal_agent.interfaces.api.product_support import (
    EVENT_APPROVAL_DECIDED,
    EVENT_APPROVAL_REQUESTED,
    EVENT_SCHEDULE_CHANGED,
    EVENT_TASK_CHANGED,
    NOTICE_STREAM_EVENTS,
    NoticeHistory,
    error_bad_request,
    error_conflict,
    feature_unavailable,
    is_loopback_host,
    iso_ts,
    redact_value,
)
from universal_agent.interfaces.api.product_views import (
    PRODUCT_EVENT_TYPES,
    approval_payload,
    product_event_view,
    sanitize_event_data,
)

# ———————————————————————————— 脱敏 ————————————————————————————


def test_redact_value_hides_sensitive_keys_recursively() -> None:
    raw = {
        "path": "notes.md",
        "content": "ok",
        "password": "p@ssw0rd",
        "api_key": "sk-live-123",
        "nested": {
            "Authorization": "Bearer abc",
            "cookie": "sid=1",
            "private_key": "-----BEGIN...",
            "token": "t-1",
            "list": [{"secret": "s"}, {"keep": 1}],
        },
        "access_key": "AKIA...",
        "max_tokens": 2048,
    }
    redacted = redact_value(raw)
    assert redacted["path"] == "notes.md"
    assert redacted["content"] == "ok"
    assert redacted["password"] == "[REDACTED]"
    assert redacted["api_key"] == "[REDACTED]"
    assert redacted["access_key"] == "[REDACTED]"
    # 相似但非敏感的键不能误伤（影响模型预算展示）
    assert redacted["max_tokens"] == 2048
    nested = redacted["nested"]
    assert nested["Authorization"] == "[REDACTED]"
    assert nested["cookie"] == "[REDACTED]"
    assert nested["private_key"] == "[REDACTED]"
    assert nested["token"] == "[REDACTED]"
    assert nested["list"][0]["secret"] == "[REDACTED]"
    assert nested["list"][1]["keep"] == 1
    assert "p@ssw0rd" not in str(redacted)


def test_redact_value_clips_long_strings_and_deep_nesting() -> None:
    long_text = "x" * 5000
    assert len(redact_value(long_text)) <= 4001
    assert redact_value(long_text).endswith("…") or len(redact_value(long_text)) <= 4000

    deep: dict[str, object] = {"leaf": 1}
    for _ in range(20):
        deep = {"next": deep}
    result = redact_value(deep)
    # 超过深度上限后被截断，不会无限递归也不会抛错
    node: object = result
    depth = 0
    while isinstance(node, dict) and "next" in node:
        node = node["next"]
        depth += 1
    assert depth <= 13


# ———————————————————————————— 审批元信息门控 ————————————————————————————


@dataclass
class _FakeRequest:
    tool_call_id: str = "call-1"
    session_id: str = "s1"
    tool: str = "write_file"
    arguments: dict[str, object] | None = None
    danger: str = "high"
    reason: str = "需要写文件"
    must_confirm: bool = False


def test_approval_payload_redacts_arguments_and_carries_timestamps() -> None:
    request = _FakeRequest(
        arguments={"path": "a.txt", "content": "hi", "password": "p", "token": "t"}
    )
    meta = {
        "requested_at": "2026-01-01T00:00:00+00:00",
        "timeout_at": "2026-01-01T00:05:00+00:00",
        "rememberable": True,
    }
    payload = approval_payload(request, meta)
    assert payload["approval_id"] == "call-1"
    assert payload["session_id"] == "s1"
    assert payload["tool_call_id"] == "call-1"
    assert payload["tool"] == "write_file"
    assert payload["arguments"]["password"] == "[REDACTED]"
    assert payload["arguments"]["token"] == "[REDACTED]"
    assert payload["arguments"]["path"] == "a.txt"
    assert payload["must_confirm"] is False
    assert payload["rememberable"] is True
    assert payload["requested_at"] == "2026-01-01T00:00:00+00:00"
    assert payload["timeout_at"] == "2026-01-01T00:05:00+00:00"


def test_approval_payload_must_confirm_forbids_remembering_and_auto_approval() -> None:
    request = _FakeRequest(must_confirm=True)
    # 即便元信息里被误写成 rememberable=True，强制确认也必须压过它
    payload = approval_payload(request, {"rememberable": True})
    assert payload["must_confirm"] is True
    assert payload["rememberable"] is False

    # 缺失元信息：未强制确认时默认可记忆（后端既有默认），强制确认仍关闭记忆
    plain = approval_payload(_FakeRequest(), None)
    assert plain["must_confirm"] is False
    assert plain["rememberable"] is True
    assert plain["requested_at"] is None and plain["timeout_at"] is None
    assert approval_payload(_FakeRequest(must_confirm=True), None)["rememberable"] is False


# ———————————————————————————— 事件白名单与脱敏 ————————————————————————————


def test_event_whitelist_excludes_internal_events() -> None:
    for hidden in ("system/message", "session/created", "step/end"):
        assert hidden not in PRODUCT_EVENT_TYPES
    for visible in (
        "goal/change",
        "todo/update",
        "approval/asked",
        "approval/decided",
        "developer/message",
        "task/lifecycle",
        "task/memory",
        "context/diagnostic",
        "turn/start",
        "assistant/message",
    ):
        assert visible in PRODUCT_EVENT_TYPES


def test_sanitize_event_data_strips_bodies_and_redacts_arguments() -> None:
    dev = sanitize_event_data(
        "developer/message", {"message": {"content": "内部指令正文"}, "source": "test"}
    )
    assert "message" not in dev
    assert dev["redacted"] is True
    assert dev["source"] == "test"
    assert "内部指令正文" not in str(dev)

    comp = sanitize_event_data("compaction", {"message": "摘要正文", "before_chars": 100})
    assert "message" not in comp and comp["redacted"] is True
    assert comp["before_chars"] == 100

    trim = sanitize_event_data("context/trimmed", {"message": "裁剪提示", "removed": 2})
    assert "message" not in trim and trim["redacted"] is True

    retry = sanitize_event_data("llm/retry", {"attempt": 1, "message": "上游错误详情"})
    assert "message" not in retry and retry["attempt"] == 1

    asked = sanitize_event_data(
        "approval/asked",
        {"tool": "http", "arguments": {"url": "https://x", "authorization": "Bearer z"}},
    )
    assert asked["arguments"]["authorization"] == "[REDACTED]"
    assert asked["arguments"]["url"] == "https://x"

    tool_call = sanitize_event_data("tool/call", {"name": "t", "arguments": {"secret": "s"}})
    assert tool_call["arguments"]["secret"] == "[REDACTED]"

    # 其它事件原样通过
    goal = sanitize_event_data("goal/change", {"operation": "pause"})
    assert goal == {"operation": "pause"}


def test_product_event_view_filters_non_whitelisted_and_serializes_time() -> None:
    when = datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)
    hidden = SimpleNamespace(seq=1, ts=when, type="system/message", data={"text": "secret"})
    assert product_event_view(hidden) is None

    shown = SimpleNamespace(
        seq=2,
        ts=when,
        type="developer/message",
        data={"message": {"content": "secret"}, "source": "s"},
    )
    view = product_event_view(shown)
    assert view is not None
    assert view["seq"] == 2
    assert view["ts"] == when.isoformat()
    assert view["type"] == "developer/message"
    assert "message" not in view["data"]
    assert "secret" not in str(view)


# ———————————————————————————— 通知历史 ————————————————————————————


def test_notice_history_bounded_summaries_and_since() -> None:
    history = NoticeHistory(maxlen=3)
    a = history.add("agent/notice", {"text": "提醒到点了", "source": "reminder"})
    b = history.add(
        EVENT_APPROVAL_REQUESTED,
        {"session_id": "s1", "tool": "write_file", "danger": "high", "must_confirm": True},
    )
    c = history.add(
        EVENT_APPROVAL_DECIDED,
        {"session_id": "s1", "tool": "write_file", "approved": False, "by": "timeout"},
    )
    assert [a["id"], b["id"], c["id"]] == [1, 2, 3]
    assert a["text"] == "提醒到点了" and a["source"] == "reminder"
    assert "write_file" in b["text"] and "逐次确认" in b["text"]
    assert "超时" in c["text"]
    assert b["session_id"] == "s1"

    d = history.add(EVENT_TASK_CHANGED, {"session_id": "s2", "message": "任务已暂停"})
    e = history.add(EVENT_SCHEDULE_CHANGED, {"schedule_id": "r1", "status": "created"})
    assert d["source"] == "task" and d["text"] == "任务已暂停"
    assert e["source"] == "schedule" and "r1" in e["text"]
    # 环形缓冲只保留最近 3 条，但序号持续递增
    assert history.last_id() == 5
    items = history.items(limit=10)
    assert [item["id"] for item in items] == [3, 4, 5]
    assert [item["id"] for item in history.items(since=4)] == [5]
    assert history.items(since=5) == []
    assert history.items(limit=0)[-1]["id"] == 5  # limit 下限钳到 1

    history.clear()
    assert history.items() == []


# ———————————————————————————— 小工具 ————————————————————————————


def test_loopback_classification_and_error_shapes() -> None:
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("testclient") is False
    assert is_loopback_host("10.0.0.7") is False
    assert is_loopback_host("") is False

    conflict = error_conflict(
        "GOAL_REVISION_MISMATCH", "r 过期", current_goal_id="g1", current_revision=3
    )
    assert isinstance(conflict, HTTPException) and conflict.status_code == 409
    assert conflict.detail["code"] == "GOAL_REVISION_MISMATCH"
    assert conflict.detail["current_goal_id"] == "g1"
    assert conflict.detail["current_revision"] == 3

    unavailable = feature_unavailable("heartbeat", "旧后端没有心跳服务")
    assert unavailable.status_code == 503
    assert unavailable.detail == {
        "code": "FEATURE_UNAVAILABLE",
        "feature": "heartbeat",
        "message": "旧后端没有心跳服务",
    }

    bad = error_bad_request("INVALID_CURSOR", "cursor 必须是整数")
    assert bad.status_code == 400 and bad.detail["code"] == "INVALID_CURSOR"

    assert iso_ts(None) is None
    when = datetime(2026, 1, 1, tzinfo=UTC)
    assert iso_ts(when) == when.isoformat()
    assert iso_ts("already") == "already"


def test_notice_stream_events_cover_product_push() -> None:
    assert "agent/notice" in NOTICE_STREAM_EVENTS
    assert EVENT_APPROVAL_REQUESTED in NOTICE_STREAM_EVENTS
    assert EVENT_APPROVAL_DECIDED in NOTICE_STREAM_EVENTS
    assert EVENT_TASK_CHANGED in NOTICE_STREAM_EVENTS
    assert EVENT_SCHEDULE_CHANGED in NOTICE_STREAM_EVENTS
    assert len(NOTICE_STREAM_EVENTS) == len(set(NOTICE_STREAM_EVENTS))
