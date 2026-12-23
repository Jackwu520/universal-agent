"""LLM 请求追踪测试：验证记录的是最终实际 payload、脱敏、分类、容量与失败隔离。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from universal_agent.kernel.errors import LlmError
from universal_agent.model.openai_compat import (
    OpenAiCompatAdapter,
    OpenAiCompatConfig,
)
from universal_agent.model.retry import (
    RetryPolicy,
    stream_with_retry,
)
from universal_agent.model.types import (
    BlockStart,
    FinishChunk,
    FinishReason,
    LlmRequest,
    LlmTraceContext,
    LlmTraceSection,
    ToolCallDelta,
    user_text,
)
from universal_agent.observability.llm_trace import (
    CATEGORIES,
    LlmTraceConfig,
    LlmTraceStore,
    classify_context,
)


def make_config(
    root: Path,
    *,
    enabled: bool = True,
    max_records: int = 500,
    max_bytes: int = 50_000_000,
    retention_days: int = 14,
    max_chars_per_field: int = 100_000,
) -> LlmTraceConfig:
    return LlmTraceConfig(
        enabled=enabled,
        root=root,
        max_records=max_records,
        max_bytes=max_bytes,
        retention_days=retention_days,
        max_chars_per_field=max_chars_per_field,
    )


def sample_payload() -> dict[str, Any]:
    return {
        "model": "test-model",
        "messages": [
            {"role": "system", "content": "你是助手"},
            {"role": "user", "content": "上一轮的问题"},
            {"role": "assistant", "content": "上一轮的回答"},
            {"role": "user", "content": "这一轮的问题"},
            {"role": "tool", "tool_call_id": "c1", "content": "工具结果"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "读文件",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }
        ],
        "stream": True,
        "temperature": 0.7,
    }


def make_request(
    *,
    session_id: str = "sess_1",
    turn_id: int = 3,
    step_id: int = 2,
    agent_role: str = "primary",
    parent_session_id: str | None = None,
    attempt: int = 1,
    retry_group: str | None = None,
    sections: tuple[LlmTraceSection, ...] = (),
    notify: Any = None,
) -> LlmRequest:
    return LlmRequest(
        model="test-model",
        messages=[user_text("hi")],
        session_id=session_id,
        trace_context=LlmTraceContext(
            request_id=f"llmreq_{agent_role}_{attempt}_{step_id}",
            session_id=session_id,
            turn_id=turn_id,
            step_id=step_id,
            task_id="task_1",
            agent_role=agent_role,
            parent_session_id=parent_session_id,
            attempt=attempt,
            retry_group=retry_group,
            sections=sections,
            notify=notify,
        ),
    )


# ——— 分类 ———


def test_classify_context_returns_all_categories() -> None:
    rows = classify_context(sample_payload(), ())
    assert [row["category"] for row in rows] == list(CATEGORIES)
    assert all(row["estimated"] is True for row in rows)


def test_classify_context_buckets_are_correct() -> None:
    rows = {row["category"]: row for row in classify_context(sample_payload(), ())}
    assert rows["system_rules"]["chars"] > 0
    assert rows["history_summary"]["chars"] > 0
    assert rows["user_input"]["chars"] > 0
    assert rows["tool_results"]["chars"] > 0
    assert rows["tool_definitions"]["chars"] > 0
    assert rows["long_term_memory"]["chars"] == 0
    assert all(row["tokens_estimate"] >= 0 for row in rows.values())


def test_classify_context_uses_real_sections() -> None:
    sections = (
        LlmTraceSection(key="memory", title="长期记忆", body="用户偏好", chars=4),
        LlmTraceSection(
            key="agents_md", title="项目约定（AGENTS.md）", body="本仓库禁止改 dist/", chars=9
        ),
        LlmTraceSection(
            key="strategy", title="策略", body="执行策略提示（程序生成）先查再答", chars=20
        ),
        LlmTraceSection(key="experience", title="经验", body="上次用 read_file", chars=10),
    )
    # 若 LlmTraceSection 不接受 body，loop.py 会在追踪开启时抛 ValidationError 打断调用。
    rows = {row["category"]: row for row in classify_context(sample_payload(), sections)}
    assert rows["long_term_memory"]["chars"] > 0
    assert "prompt:memory" in str(rows["long_term_memory"]["sources"])
    assert rows["agents_md"]["chars"] > 0
    assert "prompt:agents_md" in str(rows["agents_md"]["sources"])
    assert rows["strategy_hint"]["chars"] > 0
    assert rows["experience"]["chars"] > 0


def test_classify_context_counts_image_as_attachment() -> None:
    payload = {
        "model": "m",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看图"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                ],
            }
        ],
    }
    rows = {row["category"]: row for row in classify_context(payload, ())}
    assert rows["attachments"]["chars"] > 0
    assert "message:image_url" in rows["attachments"]["sources"]


# ——— 脱敏与有界 ———


def test_sanitize_redacts_credentials(tmp_path: Path) -> None:
    store = LlmTraceStore(make_config(tmp_path))
    payload = sample_payload()
    payload["authorization"] = "Bearer sk-secret"
    payload["api_key"] = "sk-secret"
    payload["messages"][0]["cookie"] = "session=secret"

    handle = store.begin(make_request(), payload)
    assert handle is not None
    handle.finish()

    record = store.get("llmreq_primary_1_2")
    assert record is not None
    assert record["request"]["authorization"] == "[REDACTED]"
    assert record["request"]["api_key"] == "[REDACTED]"
    assert record["request"]["messages"][0]["cookie"] == "[REDACTED]"
    # request_config 是 payload 顶层去掉 messages/tools，也必须脱敏——
    # 只脱 request 会漏掉这里的凭据键。
    assert record["request_config"]["authorization"] == "[REDACTED]"
    assert record["request_config"]["api_key"] == "[REDACTED]"
    assert "sk-secret" not in json.dumps(record, ensure_ascii=False)


def test_sanitize_replaces_image_data_url_with_reference(tmp_path: Path) -> None:
    store = LlmTraceStore(make_config(tmp_path))
    payload = {
        "model": "m",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64," + "A" * 1000},
                    }
                ],
            }
        ],
    }
    handle = store.begin(make_request(), payload)
    assert handle is not None
    handle.finish()

    record = store.get("llmreq_primary_1_2")
    assert record is not None
    url = record["request"]["messages"][0]["content"][0]["image_url"]["url"]
    assert isinstance(url, dict)
    assert url["kind"] == "image_data_ref"
    assert url["bytes"] > 1000
    assert "A" * 100 not in json.dumps(record)


def test_sanitize_truncates_long_text(tmp_path: Path) -> None:
    store = LlmTraceStore(make_config(tmp_path, max_chars_per_field=2000))
    payload = sample_payload()
    payload["messages"][1]["content"] = "长" * 10_000

    handle = store.begin(make_request(), payload)
    assert handle is not None
    handle.finish()

    record = store.get("llmreq_primary_1_2")
    assert record is not None
    value = record["request"]["messages"][1]["content"]
    assert isinstance(value, dict)
    assert value["kind"] == "truncated_text"
    assert value["chars"] == 10_000


# ——— 记录与查询 ———


def test_begin_finish_records_full_request(tmp_path: Path) -> None:
    store = LlmTraceStore(make_config(tmp_path))
    handle = store.begin(make_request(), sample_payload())
    assert handle is not None
    handle.finish()

    record = store.get("llmreq_primary_1_2")
    assert record is not None
    assert record["status"] == "ok"
    assert record["session_id"] == "sess_1"
    assert record["turn_id"] == 3
    assert record["step_id"] == 2
    assert record["agent_role"] == "primary"
    assert record["model"] == "test-model"
    assert record["request"]["messages"][1]["content"] == "上一轮的问题"
    assert record["request_config"]["temperature"] == 0.7
    assert record["tokens"]["estimated"] is True
    assert record["tokens"]["estimated_input"] > 0
    assert record["duration_ms"] is not None


def test_begin_records_system_sections_index(tmp_path: Path) -> None:
    """system 来源分节索引：按 offset 依次排列，chars 缺失时回退正文长度。"""
    store = LlmTraceStore(make_config(tmp_path))
    sections = (
        LlmTraceSection(key="identity", title="", body="你是助手", chars=4),
        LlmTraceSection(key="memory", title="长期记忆", body="用户偏好结论先行", chars=20),
        LlmTraceSection(key="tool_catalog", title="可用工具能力目录", body="工具目录", chars=0),
    )
    handle = store.begin(make_request(sections=sections), sample_payload())
    assert handle is not None
    handle.finish()

    record = store.get("llmreq_primary_1_2")
    assert record is not None
    assert record["system_sections"] == [
        {"key": "identity", "title": "", "offset": 0, "chars": 4},
        {"key": "memory", "title": "长期记忆", "offset": 6, "chars": 20},
        {"key": "tool_catalog", "title": "可用工具能力目录", "offset": 28, "chars": 4},
    ]


def test_begin_without_sections_records_empty_index(tmp_path: Path) -> None:
    store = LlmTraceStore(make_config(tmp_path))
    handle = store.begin(make_request(step_id=7), sample_payload())
    assert handle is not None
    handle.finish()

    record = store.get("llmreq_primary_1_7")
    assert record is not None
    assert record["system_sections"] == []


def test_subagent_identity_is_recorded(tmp_path: Path) -> None:
    store = LlmTraceStore(make_config(tmp_path))
    handle = store.begin(
        make_request(agent_role="subagent", parent_session_id="sess_parent", step_id=5),
        sample_payload(),
    )
    assert handle is not None
    handle.finish()

    record = store.get("llmreq_subagent_1_5")
    assert record is not None
    assert record["agent_role"] == "subagent"
    assert record["parent_session_id"] == "sess_parent"


def test_retry_attempts_are_separate_records(tmp_path: Path) -> None:
    store = LlmTraceStore(make_config(tmp_path))
    for attempt in (1, 2):
        handle = store.begin(
            make_request(attempt=attempt, retry_group="rg_test"),
            sample_payload(),
        )
        assert handle is not None
        handle.finish()

    page = store.list_requests(retry_group="rg_test")
    assert page["total"] == 2
    assert {row["attempt"] for row in page["items"]} == {1, 2}
    assert {row["request_id"] for row in page["items"]} == {
        "llmreq_primary_1_2",
        "llmreq_primary_2_2",
    }


def test_filtering_and_pagination(tmp_path: Path) -> None:
    store = LlmTraceStore(make_config(tmp_path))
    for role, step in (("primary", 1), ("primary", 2), ("subagent", 1)):
        handle = store.begin(
            make_request(agent_role=role, step_id=step),
            sample_payload(),
        )
        assert handle is not None
        handle.finish()

    assert store.list_requests()["total"] == 3
    assert store.list_requests(role="subagent")["total"] == 1
    assert store.list_requests(turn_id=3)["total"] == 3
    page = store.list_requests(limit=2, offset=1)
    assert page["total"] == 3
    assert len(page["items"]) == 2


def test_summary_exposes_tool_names_from_response(tmp_path: Path) -> None:
    """列表摘要带出本轮实际调用的工具名，前端无需逐条点开详情。"""
    store = LlmTraceStore(make_config(tmp_path))
    handle = store.begin(make_request(), sample_payload())
    assert handle is not None
    handle.on_chunk(BlockStart(index=2, kind="tool_call"))
    handle.on_chunk(ToolCallDelta(index=2, id="c1", name="read_file", arguments_delta="{}"))
    handle.on_chunk(ToolCallDelta(index=2, name="", arguments_delta=""))
    handle.on_chunk(BlockStart(index=3, kind="tool_call"))
    handle.on_chunk(ToolCallDelta(index=3, id="c2", name="shell", arguments_delta="{}"))
    handle.on_chunk(FinishChunk(reason=FinishReason.TOOL_CALLS))
    handle.finish()

    page = store.list_requests()
    assert page["total"] == 1
    row = page["items"][0]
    assert row["tool_calls"] == 2
    assert row["tool_names"] == ["read_file", "shell"]


def test_diff_and_export(tmp_path: Path) -> None:
    store = LlmTraceStore(make_config(tmp_path))
    before = sample_payload()
    after = sample_payload()
    after["tools"].append(
        {
            "type": "function",
            "function": {"name": "new_tool", "description": "新工具", "parameters": {}},
        }
    )

    for request_id, payload in (("before", before), ("after", after)):
        req = make_request()
        assert req.trace_context is not None
        req.trace_context.request_id = request_id
        handle = store.begin(req, payload)
        assert handle is not None
        handle.finish()

    diff = store.diff("before", "after")
    assert diff is not None
    assert "new_tool" in diff["tools_added"]
    assert diff["tools_removed"] == []
    assert "token 列为估算值" in diff["note"]

    exported = json.loads(store.export(session_id="sess_1"))
    assert len(exported) == 2
    assert store.raw_json("before") is not None
    assert '"model": "test-model"' in store.raw_json("before")


def test_retention_and_max_records(tmp_path: Path) -> None:
    store = LlmTraceStore(make_config(tmp_path, max_records=2, retention_days=14))
    for index in range(5):
        req = make_request()
        assert req.trace_context is not None
        req.trace_context.request_id = f"req_{index}"
        handle = store.begin(req, sample_payload())
        assert handle is not None
        handle.finish()

    records = store._records()
    assert len(records) == 2
    assert [row["request_id"] for row in records] == ["req_3", "req_4"]


def test_old_records_are_trimmed_by_retention(tmp_path: Path) -> None:
    store = LlmTraceStore(make_config(tmp_path, max_records=10, retention_days=1))
    path = store.path
    old = {
        "request_id": "old",
        "session_id": "sess_1",
        "started_ts": time.time() - 2 * 86_400,
        "status": "ok",
    }
    new = {
        "request_id": "new",
        "session_id": "sess_1",
        "started_ts": time.time(),
        "status": "ok",
    }
    path.write_text(json.dumps(old) + "\n" + json.dumps(new) + "\n", encoding="utf-8")
    store._trim_locked()
    assert [row["request_id"] for row in store._records()] == ["new"]


def test_disabled_store_returns_none_and_creates_nothing(tmp_path: Path) -> None:
    store = LlmTraceStore(make_config(tmp_path, enabled=False))
    assert store.begin(make_request(), sample_payload()) is None
    assert not store.path.exists()
    assert store.status()["enabled"] is False


def test_tracing_failure_does_not_break_store(tmp_path: Path) -> None:
    """注入不可序列化的对象也不能让 begin/finish 抛错。"""
    store = LlmTraceStore(make_config(tmp_path))
    payload = sample_payload()
    payload["bad"] = object()

    handle = store.begin(make_request(), payload)
    assert handle is not None
    handle.finish()
    assert store.list_requests()["total"] == 1


# ——— Provider 最终发送一致性 ———


def sse_body(chunks: list[dict[str, Any]]) -> bytes:
    lines = [f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


async def test_traced_payload_matches_actual_http_body(tmp_path: Path) -> None:
    """追踪记录必须与真正 POST 出去的 JSON body 完全一致（脱敏前）。"""
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(req.content)
        return httpx.Response(
            200,
            content=sse_body(
                [{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]
            ),
        )

    store = LlmTraceStore(make_config(tmp_path))
    config = OpenAiCompatConfig(
        base_url="https://gateway.test/v1",
        api_key=SecretStr("sk-test"),
    )
    adapter = OpenAiCompatAdapter(config, transport=httpx.MockTransport(handler))
    adapter._trace_store = store

    req = make_request()
    chunks = [chunk async for chunk in adapter.stream(req)]
    assert chunks[-1].type == "finish"

    record = store.get("llmreq_primary_1_2")
    assert record is not None
    assert record["request"] == captured["payload"]
    assert record["status"] == "ok"
    assert record["response"]["text"] == "ok"


async def test_adapter_finish_on_error_records_status(tmp_path: Path) -> None:
    store = LlmTraceStore(make_config(tmp_path))
    config = OpenAiCompatConfig(
        base_url="https://gateway.test/v1",
        api_key=SecretStr("sk-test"),
    )
    adapter = OpenAiCompatAdapter(
        config,
        transport=httpx.MockTransport(lambda _: httpx.Response(429, content=b'{"error":"slow"}')),
    )
    adapter._trace_store = store

    with pytest.raises(LlmError):
        [chunk async for chunk in adapter.stream(make_request())]

    record = store.get("llmreq_primary_1_2")
    assert record is not None
    assert record["status"] == "error"
    assert record["error"] is not None


async def test_disabled_trace_does_not_affect_stream() -> None:
    config = OpenAiCompatConfig(
        base_url="https://gateway.test/v1",
        api_key=SecretStr("sk-test"),
    )
    adapter = OpenAiCompatAdapter(
        config,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                content=sse_body(
                    [{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]
                ),
            )
        ),
    )
    adapter._trace_store = LlmTraceStore(make_config(Path("/tmp/unused"), enabled=False))

    chunks = [chunk async for chunk in adapter.stream(make_request())]
    assert chunks[-1].type == "finish"


async def test_retry_chain_records_distinct_request_ids(tmp_path: Path) -> None:
    """重试必须产生独立 request_id，否则 detail/raw 只能取到第一条。

    复现 Agent Loop 的真实链路：on_attempt 回调在每次 HTTP 请求前更新 ctx，
    重试时换发新 id（与 loop.py 的 _trace_attempt 一致），同一 retry_group 归因。
    """
    from universal_agent.model.types import new_llm_request_id

    store = LlmTraceStore(make_config(tmp_path))
    config = OpenAiCompatConfig(
        base_url="https://gateway.test/v1",
        api_key=SecretStr("sk-test"),
    )
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, content=b'{"error":"slow down"}')
        return httpx.Response(
            200,
            content=sse_body(
                [{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]
            ),
        )

    adapter = OpenAiCompatAdapter(config, transport=httpx.MockTransport(handler))
    adapter._trace_store = store
    req = make_request(retry_group="rg_retry_test")
    ctx = req.trace_context
    assert ctx is not None

    async def on_attempt(attempt: int) -> None:
        if attempt > 1:
            ctx.request_id = new_llm_request_id()
        ctx.attempt = attempt

    chunks = [
        chunk
        async for chunk in stream_with_retry(
            lambda: adapter.stream(req),
            RetryPolicy(max_attempts=3, base_delay=0.0, max_delay=0.0),
            on_attempt=on_attempt,
        )
    ]
    assert chunks[-1].type == "finish"

    page = store.list_requests(retry_group="rg_retry_test")
    assert page["total"] == 2, "两次 HTTP 请求应产生两条独立记录"
    ids = {row["request_id"] for row in page["items"]}
    assert len(ids) == 2, "request_id 不得在重试间复用"
    attempts = sorted(row["attempt"] for row in page["items"])
    assert attempts == [1, 2]
    for row in page["items"]:
        # 每条记录都能通过 detail/raw 访问到（id 唯一）。
        assert store.get(row["request_id"]) is not None
        assert store.raw_json(row["request_id"]) is not None
