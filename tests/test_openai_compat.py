"""OpenAI 兼容适配器契约测试：用 MockTransport 喂真实 SSE 字节流。

不启真端口：MockTransport 走的是 httpx 的正常请求栈（含 SSE 行解析），
只是把 socket 换成了可编程响应，比本地 http server 更稳定、更快。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from universal_agent.kernel.errors import ErrorCode, LlmError
from universal_agent.llm.fold import fold_chunks
from universal_agent.llm.openai_compat import (
    OpenAiCompatAdapter,
    OpenAiCompatConfig,
    to_usage,
)
from universal_agent.llm.types import (
    AssistantMessage,
    FinishReason,
    LlmRequest,
    TextBlock,
    ToolCallBlock,
    ToolSchema,
    Usage,
    tool_result,
    user_text,
)


def sse_body(chunks: list[dict[str, Any]], *, done: bool = True) -> bytes:
    lines = [f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n" for chunk in chunks]
    if done:
        lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


def delta(**fields: Any) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": fields}]}


def make_adapter(
    handler: Callable[[httpx.Request], httpx.Response],
    **overrides: Any,
) -> OpenAiCompatAdapter:
    config = OpenAiCompatConfig(
        base_url="https://gateway.test/v1",
        api_key=SecretStr("sk-test"),
        **overrides,
    )
    return OpenAiCompatAdapter(config, transport=httpx.MockTransport(handler))


async def collect(adapter: OpenAiCompatAdapter, request: LlmRequest) -> list[Any]:
    return [chunk async for chunk in adapter.stream(request)]


def request(**overrides: Any) -> LlmRequest:
    defaults: dict[str, Any] = {
        "model": "test-model",
        "messages": [user_text("hi")],
    }
    defaults.update(overrides)
    return LlmRequest(**defaults)


async def test_text_stream_produces_expected_chunks() -> None:
    body = sse_body(
        [
            delta(role="assistant", content=""),
            delta(content="Hel"),
            delta(content="lo"),
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
    )
    adapter = make_adapter(lambda _: httpx.Response(200, content=body))

    chunks = await collect(adapter, request())

    assert [chunk.type for chunk in chunks] == [
        "block-start",
        "text-delta",
        "text-delta",
        "block-end",
        "finish",
    ]
    folded = fold_chunks(chunks)
    assert folded.message.text == "Hello"
    assert folded.finish is FinishReason.STOP


async def test_tool_call_deltas_are_assembled() -> None:
    body = sse_body(
        [
            delta(
                tool_calls=[
                    {"index": 0, "id": "call_a", "function": {"name": "read_file", "arguments": ""}}
                ]
            ),
            delta(tool_calls=[{"index": 0, "function": {"arguments": '{"path": "a'}}]),
            delta(tool_calls=[{"index": 0, "function": {"arguments": '.txt"}'}}]),
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        ]
    )
    adapter = make_adapter(lambda _: httpx.Response(200, content=body))

    folded = fold_chunks(await collect(adapter, request()))

    call = folded.message.tool_calls[0]
    assert call.id == "call_a"
    assert call.name == "read_file"
    assert call.arguments == {"path": "a.txt"}
    assert folded.finish is FinishReason.TOOL_CALLS


async def test_reasoning_delta_is_separate_block() -> None:
    body = sse_body(
        [
            delta(reasoning_content="think"),
            delta(content="answer"),
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
    )
    adapter = make_adapter(lambda _: httpx.Response(200, content=body))

    folded = fold_chunks(await collect(adapter, request()))

    assert [type(block).__name__ for block in folded.message.content] == [
        "ReasoningBlock",
        "TextBlock",
    ]


async def test_payload_contains_tools_and_session_header() -> None:
    captured: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["auth"] = req.headers.get("authorization")
        captured["session"] = req.headers.get("x-session-id")
        captured["payload"] = json.loads(req.content)
        return httpx.Response(200, content=sse_body([{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]))

    adapter = make_adapter(handler, session_header="X-Session-Id", headers={"X-Extra": "1"})
    req = request(
        session_id="s_123",
        tools=[ToolSchema(name="read_file", description="read", parameters={"type": "object"})],
    )

    await collect(adapter, req)

    assert captured["auth"] == "Bearer sk-test"
    assert captured["session"] == "s_123"
    payload = captured["payload"]
    assert payload["stream"] is True
    assert payload["stream_options"] == {"include_usage": True}
    assert payload["tools"][0]["function"]["name"] == "read_file"
    assert payload["model"] == "test-model"


async def test_usage_is_emitted_before_finish() -> None:
    body = sse_body(
        [
            delta(content="hi"),
            {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "prompt_tokens_details": {"cached_tokens": 60},
                },
            },
        ]
    )
    adapter = make_adapter(lambda _: httpx.Response(200, content=body))

    chunks = await collect(adapter, request())

    types = [chunk.type for chunk in chunks]
    assert "usage" in types and types[-1] == "finish"
    # 唯一强约束：usage 必须在 finish 之前（折叠器取最后一条 usage 上报成本）
    assert types.index("usage") < types.index("finish")
    assert chunks[types.index("usage")].usage == Usage(
        input_tokens=40, output_tokens=20, cache_read_tokens=60
    )


async def test_rate_limit_is_retryable() -> None:
    adapter = make_adapter(lambda _: httpx.Response(429, content=b'{"error":"slow down"}'))

    with pytest.raises(LlmError) as excinfo:
        await collect(adapter, request())

    assert excinfo.value.code is ErrorCode.LLM_RATE_LIMITED
    assert excinfo.value.retryable is True


async def test_auth_error_is_not_retryable() -> None:
    adapter = make_adapter(lambda _: httpx.Response(401, content=b"nope"))

    with pytest.raises(LlmError) as excinfo:
        await collect(adapter, request())

    assert excinfo.value.code is ErrorCode.LLM_AUTH
    assert excinfo.value.retryable is False


async def test_server_error_is_retryable() -> None:
    adapter = make_adapter(lambda _: httpx.Response(503, content=b"down"))

    with pytest.raises(LlmError) as excinfo:
        await collect(adapter, request())

    assert excinfo.value.code is ErrorCode.LLM_HTTP_ERROR
    assert excinfo.value.retryable is True


async def test_missing_finish_reason_becomes_error_finish() -> None:
    body = sse_body([delta(content="cut")])
    adapter = make_adapter(lambda _: httpx.Response(200, content=body))

    folded = fold_chunks(await collect(adapter, request()))

    assert folded.finish is FinishReason.ERROR
    assert folded.message.interrupted is True
    assert folded.message.text == "cut"


async def test_malformed_json_is_bad_response() -> None:
    adapter = make_adapter(
        lambda _: httpx.Response(200, content=b'data: {"choices": [oops\n\ndata: [DONE]\n\n')
    )

    with pytest.raises(LlmError) as excinfo:
        await collect(adapter, request())

    assert excinfo.value.code is ErrorCode.LLM_BAD_RESPONSE


async def test_provider_error_payload_is_raised() -> None:
    body = sse_body([{"error": {"message": "context length exceeded", "type": "invalid_request"}}])
    adapter = make_adapter(lambda _: httpx.Response(200, content=body))

    with pytest.raises(LlmError, match="context length exceeded"):
        await collect(adapter, request())


async def test_tool_result_and_assistant_conversion() -> None:
    """回传历史时必须能还原 tool_calls 与 tool 消息，否则第二轮请求会被 provider 拒。"""
    from universal_agent.llm.openai_compat import to_openai_messages

    messages = [
        user_text("read it"),
        AssistantMessage(
            content=[TextBlock(text="ok"), ToolCallBlock(id="c1", name="read_file", arguments={"path": "a"})]
        ),
        tool_result("c1", "content"),
    ]

    converted = to_openai_messages(messages)

    assert converted[1]["tool_calls"][0]["function"]["arguments"] == '{"path": "a"}'
    assert converted[2] == {"role": "tool", "tool_call_id": "c1", "content": "content"}


def test_usage_schema_anthropic_does_not_subtract() -> None:
    raw = {
        "input_tokens": 100,
        "output_tokens": 5,
        "cache_read_input_tokens": 30,
        "cache_creation_input_tokens": 7,
    }

    usage = to_usage(raw, "anthropic")

    assert usage == Usage(
        input_tokens=100, output_tokens=5, cache_read_tokens=30, cache_write_tokens=7
    )
