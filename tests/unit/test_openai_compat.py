"""OpenAI 兼容适配器契约测试：用 MockTransport 喂真实 SSE 字节流。

不启真端口：MockTransport 走的是 httpx 的正常请求栈（含 SSE 行解析），
只是把 socket 换成了可编程响应，比本地 http server 更稳定、更快。
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from universal_agent.kernel.errors import (
    ErrorCode,
    LlmError,
)
from universal_agent.model.fold import fold_chunks
from universal_agent.model.openai_compat import (
    OpenAiCompatAdapter,
    OpenAiCompatConfig,
    to_usage,
)
from universal_agent.model.types import (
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
        return httpx.Response(
            200,
            content=sse_body(
                [{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]
            ),
        )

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
    from universal_agent.model.openai_compat import to_openai_messages

    messages = [
        user_text("read it"),
        AssistantMessage(
            content=[
                TextBlock(text="ok"),
                ToolCallBlock(id="c1", name="read_file", arguments={"path": "a"}),
            ]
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


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("http://127.0.0.1:11434/v1", True),
        ("http://localhost:11434/v1", True),
        ("http://[::1]:11434/v1", True),
        ("https://dashscope.aliyuncs.com/compatible-mode/v1", False),
        ("not a url", False),
    ],
)
def test_loopback_endpoints_are_recognised(base_url: str, expected: bool) -> None:
    """环回地址不能走代理：系统代理转发不了它，本地 Ollama 会返回 **502 且响应体为空**。

    这条是实测出来的：同一请求 `trust_env=False` 200（0.7s），`trust_env=True` 502（0.1s）。
    """
    from universal_agent.model.openai_compat import _is_loopback

    assert _is_loopback(base_url) is expected


# ——— 附图：tool 消息带图时的协议转换 ———
#
# OpenAI 协议的 `tool` 角色**只接受字符串**，图片塞不进去。所以要拆成两条消息：
# `tool(文本)` 紧跟 `user(说明 + 图)`。这不是我们的发明，是协议约束下的唯一走法；
# 实测 ollama /v1 接受这个顺序并能正确识别图里的内容。
#
# 另一条纪律：历史里只存 `file://` 路径，**编码发生在发请求这一刻**。
# 一张 1080p 截图 base64 之后 3~4MB，进 JSONL 会让日志按 GB 增长。


def test_tool_result_with_an_image_becomes_two_messages(tmp_path) -> None:
    from universal_agent.model.openai_compat import to_openai_messages
    from universal_agent.model.types import (
        ImageBlock,
        ToolResultMessage,
    )

    picture = tmp_path / "view.jpg"
    picture.write_bytes(b"\xff\xd8\xff\xd9")

    messages = [
        user_text("看一眼屏幕"),
        AssistantMessage(
            content=[
                TextBlock(text=""),
                ToolCallBlock(id="c1", name="mobile_observe", arguments={}),
            ]
        ),
        ToolResultMessage(
            tool_call_id="c1",
            content=[
                TextBlock(text="前台：com.android.settings"),
                ImageBlock(media_type="image/jpeg", url=picture.as_uri()),
            ],
        ),
    ]

    converted = to_openai_messages(messages)

    assert len(converted) == 4, "tool + 附图 user 是两条消息，不能被合并"
    assert converted[2]["role"] == "tool"
    assert converted[2]["content"] == "前台：com.android.settings"
    assert converted[3]["role"] == "user"
    parts = converted[3]["content"]
    assert parts[0]["type"] == "text" and "截图" in parts[0]["text"]
    assert parts[1]["type"] == "image_url"
    assert parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_missing_image_file_does_not_break_the_request(tmp_path) -> None:
    """图丢了只是少一份证据，不该让整次请求失败。"""
    from universal_agent.model.openai_compat import to_openai_messages
    from universal_agent.model.types import (
        ImageBlock,
        ToolResultMessage,
    )

    gone = tmp_path / "nope.jpg"
    messages = [
        ToolResultMessage(
            tool_call_id="c1",
            content=[
                TextBlock(text="已截图"),
                ImageBlock(media_type="image/jpeg", url=gone.as_uri()),
            ],
        )
    ]

    converted = to_openai_messages(messages)

    assert [entry["role"] for entry in converted] == ["tool"], (
        "读不到图就不该硬塞一条空的 user 消息"
    )
    # 但"没给成"必须说出来：工具的文字里还写着"已附图"，不说模型会以为自己看过画面。
    assert "附图读取失败" in converted[0]["content"]
    assert "你没有看到画面" in converted[0]["content"]
    assert converted[0]["content"].startswith("已截图"), "原来的文字照常保留"


def _picture(tmp_path, name: str, payload: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(payload)
    return path.as_uri()


def _two_calls() -> AssistantMessage:
    return AssistantMessage(
        content=[
            ToolCallBlock(id="c1", name="mobile_observe", arguments={}),
            ToolCallBlock(id="c2", name="mobile_tap", arguments={}),
        ]
    )


def test_consecutive_tool_results_put_all_pictures_in_one_user_message(tmp_path) -> None:
    """两条结果都带图时不能"tool、图、tool、图"地插：严格的网关要求同一次
    assistant(tool_calls) 的 tool 结果连在一起，中间插一条 user 会被拒。
    正确的形状是全部 tool 在前，图合成一条 user 在后，并说明每张图属于哪次调用。"""
    from universal_agent.model.openai_compat import to_openai_messages
    from universal_agent.model.types import (
        ImageBlock,
        ToolResultMessage,
    )

    messages = [
        user_text("看一眼"),
        _two_calls(),
        ToolResultMessage(
            tool_call_id="c1",
            content=[
                TextBlock(text="前台：桌面"),
                ImageBlock(
                    media_type="image/jpeg", url=_picture(tmp_path, "a.jpg", b"\xff\xd8\xa0")
                ),
            ],
        ),
        ToolResultMessage(
            tool_call_id="c2",
            content=[
                TextBlock(text="已点击"),
                ImageBlock(
                    media_type="image/jpeg", url=_picture(tmp_path, "b.jpg", b"\xff\xd8\xb0")
                ),
            ],
        ),
    ]

    converted = to_openai_messages(messages)

    assert [entry["role"] for entry in converted] == [
        "user",
        "assistant",
        "tool",
        "tool",
        "user",
    ]
    assert [entry["tool_call_id"] for entry in converted[2:4]] == ["c1", "c2"]
    assert converted[2]["content"] == "前台：桌面"
    parts = converted[4]["content"]
    assert parts[0]["type"] == "text"
    assert "第 1 张来自 mobile_observe" in parts[0]["text"]
    assert "第 2 张来自 mobile_tap" in parts[0]["text"]
    pictures = parts[1:]
    assert [part["type"] for part in pictures] == ["image_url", "image_url"]
    # 顺序不能反：说明里说第 1 张是 observe 的，它就必须真是 observe 的。
    assert pictures[0]["image_url"]["url"].endswith(base64.b64encode(b"\xff\xd8\xa0").decode())
    assert pictures[1]["image_url"]["url"].endswith(base64.b64encode(b"\xff\xd8\xb0").decode())


def test_two_pictures_from_one_result_say_they_come_from_one_result(tmp_path) -> None:
    """说明要讲清是"一条结果的两张"，不是"两条结果各一张"。"""
    from universal_agent.model.openai_compat import to_openai_messages
    from universal_agent.model.types import (
        ImageBlock,
        ToolResultMessage,
    )

    messages = [
        AssistantMessage(content=[ToolCallBlock(id="c1", name="mobile_screenshot", arguments={})]),
        ToolResultMessage(
            tool_call_id="c1",
            content=[
                TextBlock(text="已截图"),
                ImageBlock(media_type="image/jpeg", url=_picture(tmp_path, "a.jpg", b"\xff\xd8")),
                ImageBlock(media_type="image/jpeg", url=_picture(tmp_path, "b.jpg", b"\xff\xd9")),
            ],
        ),
    ]

    converted = to_openai_messages(messages)

    assert [entry["role"] for entry in converted] == ["assistant", "tool", "user"]
    parts = converted[2]["content"]
    assert parts[0] == {
        "type": "text",
        "text": "上面那条工具结果附带了 2 张截图，按先后顺序给你看。",
    }
    assert [part["type"] for part in parts[1:]] == ["image_url", "image_url"]


def test_one_missing_picture_keeps_the_other_and_says_which_one_is_gone(tmp_path) -> None:
    """一张读不到只影响它自己那条结果：另一张照发，说明里的序号按实际发出的算。"""
    from universal_agent.model.openai_compat import to_openai_messages
    from universal_agent.model.types import (
        ImageBlock,
        ToolResultMessage,
    )

    messages = [
        _two_calls(),
        ToolResultMessage(
            tool_call_id="c1",
            content=[
                TextBlock(text="甲"),
                ImageBlock(
                    media_type="image/jpeg", url=_picture(tmp_path, "kept.jpg", b"\xff\xd8")
                ),
            ],
        ),
        ToolResultMessage(
            tool_call_id="c2",
            content=[
                TextBlock(text="乙"),
                ImageBlock(media_type="image/jpeg", url=(tmp_path / "gone.jpg").as_uri()),
            ],
        ),
    ]

    converted = to_openai_messages(messages)

    assert [entry["role"] for entry in converted] == ["assistant", "tool", "tool", "user"]
    assert converted[1]["content"] == "甲", "读得到图的那条结果，文字不变"
    assert "附图读取失败" in converted[2]["content"]
    assert converted[2]["content"].startswith("乙")
    parts = converted[3]["content"]
    assert [part["type"] for part in parts] == ["text", "image_url"]
    assert "第 1 张来自 mobile_observe" in parts[0]["text"]
    assert "mobile_tap" not in parts[0]["text"], "没发出去的图不该出现在说明里"


def test_pictures_are_sent_before_the_next_user_message(tmp_path) -> None:
    """一串工具结果后面还有 user 消息：图的 user 消息必须紧跟 tool 结果，不能越过它。"""
    from universal_agent.model.openai_compat import to_openai_messages
    from universal_agent.model.types import (
        ImageBlock,
        ToolResultMessage,
    )

    messages = [
        AssistantMessage(content=[ToolCallBlock(id="c1", name="mobile_observe", arguments={})]),
        ToolResultMessage(
            tool_call_id="c1",
            content=[
                TextBlock(text="前台：桌面"),
                ImageBlock(media_type="image/jpeg", url=_picture(tmp_path, "a.jpg", b"\xff\xd8")),
            ],
        ),
        user_text("继续"),
    ]

    converted = to_openai_messages(messages)

    assert [entry["role"] for entry in converted] == ["assistant", "tool", "user", "user"]
    assert converted[2]["content"][0]["text"] == "上面那条工具结果附带了截图，现在给你看。"
    assert converted[3]["content"] == "继续"


def test_unreadable_picture_in_a_user_message_is_announced(tmp_path) -> None:
    """用户自己附的图读不到，同样要说出来。"""
    from universal_agent.model.openai_compat import to_openai_messages
    from universal_agent.model.types import (
        ImageBlock,
        UserMessage,
    )

    message = UserMessage(
        content=[
            TextBlock(text="这是什么"),
            ImageBlock(media_type="image/png", url=(tmp_path / "gone.png").as_uri()),
        ]
    )

    converted = to_openai_messages([message])

    parts = converted[0]["content"]
    assert parts[0] == {"type": "text", "text": "这是什么"}
    assert "附图读取失败" in parts[-1]["text"]
    assert not [part for part in parts if part["type"] == "image_url"]


def test_history_keeps_the_path_not_the_bytes(tmp_path) -> None:
    """会话里存的是路径：base64 进历史会让每条日志变成几 MB。"""
    from universal_agent.model.types import (
        ImageBlock,
        ToolResultMessage,
    )

    picture = tmp_path / "view.jpg"
    picture.write_bytes(b"\xff\xd8\xff\xd9")
    message = ToolResultMessage(
        tool_call_id="c1",
        content=[ImageBlock(media_type="image/jpeg", url=picture.as_uri())],
    )

    dumped = json.dumps(message.model_dump(mode="json"))

    assert picture.as_uri() in dumped
    assert "base64," not in dumped
    assert len(dumped) < 500


def test_usage_parses_reasoning_tokens_without_double_counting() -> None:
    """T14（离线）：reasoning_tokens 是拆分视图，计入 output 的一部分，不重复计费。"""
    raw = {
        "prompt_tokens": 100,
        "completion_tokens": 64,
        "prompt_tokens_details": {"cached_tokens": 20},
        "completion_tokens_details": {"reasoning_tokens": 60},
    }

    usage = to_usage(raw, "openai")

    assert usage.input_tokens == 80
    assert usage.cache_read_tokens == 20
    assert usage.output_tokens == 64
    assert usage.reasoning_tokens == 60
    assert usage.total() == 80 + 64 + 20


def test_usage_reasoning_tokens_default_zero_for_missing_and_anthropic() -> None:
    openai = to_usage({"prompt_tokens": 10, "completion_tokens": 5}, "openai")
    assert openai.reasoning_tokens == 0

    anthropic = to_usage(
        {
            "input_tokens": 10,
            "output_tokens": 5,
            "completion_tokens_details": {"reasoning_tokens": 4},
        },
        "anthropic",
    )
    assert anthropic.reasoning_tokens == 0


# ——— A01：程序说明出口渲染 ———
#
# 随附件自动生成的说明独立保存（UserMessage.program_note），**出口才渲染**：
# 作为独立 text part 放在用户原话之前，带明确标记。没有说明时行为与从前逐字一致。


def test_program_note_prepended_as_separate_text_part() -> None:
    """带 program_note 的纯文本消息：说明在前、原话在后，两个独立 text part。"""
    from universal_agent.model.openai_compat import to_openai_messages
    from universal_agent.model.types import UserMessage

    message = UserMessage(content=[TextBlock(text="解出这道题")], program_note="附件清单…")
    converted = to_openai_messages([message])

    assert converted[0]["role"] == "user"
    parts = converted[0]["content"]
    assert [p["type"] for p in parts] == ["text", "text"]
    assert parts[0]["text"].startswith("[程序说明·随附件自动生成]")
    assert "附件清单…" in parts[0]["text"]
    assert parts[1]["text"] == "解出这道题"


def test_program_note_with_images_stays_before_text_and_image_parts() -> None:
    """带图消息：说明 text part 在最前，原话次之，图片最后。"""
    from universal_agent.model.openai_compat import to_openai_messages
    from universal_agent.model.types import ImageBlock, UserMessage

    message = UserMessage(
        content=[
            TextBlock(text="看图"),
            ImageBlock(media_type="image/png", data_base64="ZmFrZQ=="),
        ],
        program_note="图片已作为附图附上",
    )
    converted = to_openai_messages([message])

    parts = converted[0]["content"]
    assert [p["type"] for p in parts] == ["text", "text", "image_url"]
    assert "图片已作为附图附上" in parts[0]["text"]
    assert parts[1]["text"] == "看图"


def test_no_program_note_keeps_wire_format_unchanged() -> None:
    """没有 program_note：纯文本仍是字符串（不是数组），与从前逐字一致。"""
    from universal_agent.model.openai_compat import to_openai_messages
    from universal_agent.model.types import UserMessage

    plain = to_openai_messages([UserMessage(content=[TextBlock(text="hi")])])
    assert plain[0]["content"] == "hi"

    noted = to_openai_messages([UserMessage(content=[TextBlock(text="hi")], program_note="n")])
    assert isinstance(noted[0]["content"], list)


def test_user_message_text_property_excludes_program_note() -> None:
    """`.text` 只拼 content——约束抽取/回查/展示天然看不到程序说明。"""
    from universal_agent.model.types import UserMessage

    message = UserMessage(content=[TextBlock(text="原话")], program_note="程序说明")
    assert message.text == "原话"
