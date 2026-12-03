"""Phase 8：真实 provider 适配器的离线测试。

这一组测试刻意**不碰网络**：transport 被替换成假实现，所以能精确断言
"发出去的字节"和"解析回来的结构"。真实调用放在 real_run.py 里做，
两者分工明确——单元测试守翻译逻辑，联调脚本验证真实链路。
"""

from __future__ import annotations

import json
import unittest

from agent.compaction import CompactionConfig
from agent.core import Agent
from agent.llm import Message, TokenUsage, ToolCall
from agent.llm.openai_compat import (
    LLMError,
    OpenAIConfig,
    OpenAICompatibleLLM,
    _map_usage,
    _parse_tool_call,
)
from agent.tools import ToolDefinition, ToolRegistry


def make_config(**overrides) -> OpenAIConfig:
    base = dict(
        base_url="https://example.test/v1",
        api_key="sk-test",
        model="beam-contributor",
        provider="test-provider",
        max_tokens=256,
        session_header="x-session",
    )
    base.update(overrides)
    return OpenAIConfig(**base)


def completion(content: str | None = None, tool_calls=None, usage=None, finish="stop"):
    message: dict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": "cmpl-1",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": usage or {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
    }


class FakeTransport:
    """按顺序回放预置响应，并记录每次请求的 body / headers。"""

    def __init__(self, responses):
        # responses: list[tuple[int, dict | bytes]]
        self.responses = list(responses)
        self.requests: list[dict] = []

    def __call__(self, url, headers, body, timeout):
        self.requests.append(
            {"url": url, "headers": dict(headers), "body": json.loads(body.decode("utf-8"))}
        )
        status, payload = self.responses.pop(0)
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        return status, raw


class TestWireTranslation(unittest.TestCase):
    def test_payload_omits_tools_when_empty(self):
        llm = OpenAICompatibleLLM(make_config(), transport=FakeTransport([]))
        payload = llm.build_payload([Message(role="user", content="hi")], [])
        self.assertNotIn("tools", payload)   # 空数组 ≠ 没有字段
        self.assertNotIn("tool_choice", payload)
        self.assertEqual(payload["model"], "beam-contributor")
        self.assertEqual(payload["max_tokens"], 256)

    def test_payload_wraps_tool_specs_in_function(self):
        llm = OpenAICompatibleLLM(make_config(), transport=FakeTransport([]))
        specs = [{"name": "calculator", "description": "算数", "parameters": {"type": "object"}}]
        payload = llm.build_payload([Message(role="user", content="hi")], specs)
        self.assertEqual(payload["tools"][0]["type"], "function")
        self.assertEqual(payload["tools"][0]["function"]["name"], "calculator")
        self.assertEqual(payload["tool_choice"], "auto")

    def test_assistant_tool_call_arguments_become_json_string(self):
        llm = OpenAICompatibleLLM(make_config(), transport=FakeTransport([]))
        msg = Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="call_1", name="calculator", arguments={"expression": "1+1"})],
        )
        wire = llm.build_payload([msg], [])["messages"][0]
        self.assertIsNone(wire["content"])  # 无正文时保留 null，不删字段
        args = wire["tool_calls"][0]["function"]["arguments"]
        self.assertIsInstance(args, str)     # 必须是字符串
        self.assertEqual(json.loads(args), {"expression": "1+1"})

    def test_tool_message_keeps_call_id(self):
        llm = OpenAICompatibleLLM(make_config(), transport=FakeTransport([]))
        wire = llm.build_payload(
            [Message(role="tool", content="391", tool_call_id="call_1")], []
        )["messages"][0]
        self.assertEqual(wire["tool_call_id"], "call_1")

    def test_session_header_only_when_configured_and_keyed(self):
        llm = OpenAICompatibleLLM(make_config(), transport=FakeTransport([]))
        self.assertEqual(llm.build_headers("abc")["x-session"], "abc")
        self.assertNotIn("x-session", llm.build_headers(None))

        no_header = OpenAICompatibleLLM(make_config(session_header=None), transport=FakeTransport([]))
        self.assertNotIn("x-session", no_header.build_headers("abc"))

    def test_authorization_and_user_agent_always_present(self):
        llm = OpenAICompatibleLLM(make_config(), transport=FakeTransport([]))
        headers = llm.build_headers("abc")
        self.assertEqual(headers["Authorization"], "Bearer sk-test")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertTrue(headers["User-Agent"])  # 缺 UA 会被 Cloudflare 1010 拦掉


class TestResponseTranslation(unittest.TestCase):
    def test_parse_content_and_finish_reason(self):
        llm = OpenAICompatibleLLM(make_config(), transport=FakeTransport([]))
        resp = llm.parse_response(completion("你好", finish="length"))
        self.assertEqual(resp.content, "你好")
        self.assertEqual(resp.finish_reason, "length")

    def test_null_content_becomes_empty_string(self):
        llm = OpenAICompatibleLLM(make_config(), transport=FakeTransport([]))
        resp = llm.parse_response(completion(None, tool_calls=[
            {"id": "c1", "type": "function", "function": {"name": "calculator", "arguments": "{}"}}
        ]))
        self.assertEqual(resp.content, "")
        self.assertEqual(resp.tool_calls[0].name, "calculator")

    def test_missing_choices_raises(self):
        llm = OpenAICompatibleLLM(make_config(), transport=FakeTransport([]))
        with self.assertRaises(LLMError):
            llm.parse_response({"error": {"type": "weird"}})

    def test_invalid_arguments_json_is_flagged_not_raised(self):
        call = _parse_tool_call(
            {"id": "c1", "function": {"name": "calculator", "arguments": "{bad json"}}
        )
        self.assertEqual(call.arguments, {})
        self.assertIsNotNone(call.arguments_error)
        # 名字/ID 不能丢：工具执行器要靠它把错误回给模型
        self.assertEqual(call.id, "c1")
        self.assertEqual(call.name, "calculator")

    def test_arguments_already_object_is_accepted(self):
        call = _parse_tool_call(
            {"id": "c1", "function": {"name": "calculator", "arguments": {"expression": "2*3"}}}
        )
        self.assertEqual(call.arguments, {"expression": "2*3"})
        self.assertIsNone(call.arguments_error)


class TestUsageMapping(unittest.TestCase):
    def test_cached_tokens_are_subtracted_from_prompt(self):
        # 实测形状：prompt 含缓存，opencode.tokens.input 不含缓存
        usage = _map_usage(
            {
                "prompt_tokens": 2210,
                "completion_tokens": 31,
                "prompt_tokens_details": {"cached_tokens": 2176},
                "opencode": {"tokens": {"input": 34, "output": 31, "cache_read": 2176}},
            }
        )
        self.assertEqual(usage.input_tokens, 34)
        self.assertEqual(usage.cache_read_tokens, 2176)
        self.assertEqual(usage.output_tokens, 31)
        # total 必须等于 provider 的 prompt+completion，不能把缓存重复计价
        self.assertEqual(usage.total(), 2210 + 31)

    def test_vendor_block_fallback(self):
        usage = _map_usage(
            {
                "prompt_tokens": 100,
                "completion_tokens": 5,
                "opencode": {"tokens": {"cache_read": 80, "cache_write_5m": 20, "reasoning": 2}},
            }
        )
        self.assertEqual(usage.cache_read_tokens, 80)
        self.assertEqual(usage.cache_write_tokens, 20)
        self.assertEqual(usage.input_tokens, 0)  # 100-80-20，不为负
        self.assertEqual(usage.reasoning_tokens, 2)

    def test_standard_fields_win_over_vendor_block(self):
        usage = _map_usage(
            {
                "prompt_tokens": 50,
                "completion_tokens": 5,
                "prompt_tokens_details": {"cached_tokens": 20, "cache_creation_tokens": 10},
                "opencode": {"tokens": {"cache_read": 999, "input": 1}},
            }
        )
        self.assertEqual(usage.cache_read_tokens, 20)
        self.assertEqual(usage.cache_write_tokens, 10)
        self.assertEqual(usage.input_tokens, 20)


class TestUsageSchema(unittest.TestCase):
    """同一笔真实调用，两种口径必须映射到同一组四桶。

    openai:    prompt 2210 = input 34 + cached 2176
    anthropic: input 34, cache_read 2176（本来就是分开报的）
    两条路径的结果必须一模一样，否则换个 provider 账就变了。
    """

    def test_same_call_maps_to_same_buckets_in_both_schemas(self):
        openai_side = _map_usage(
            {
                "prompt_tokens": 2210,
                "completion_tokens": 31,
                "prompt_tokens_details": {"cached_tokens": 2176},
            },
            schema="openai",
        )
        anthropic_side = _map_usage(
            {
                "input_tokens": 34,
                "output_tokens": 31,
                "cache_read_input_tokens": 2176,
                "cache_creation_input_tokens": 0,
            },
            schema="anthropic",
        )
        self.assertEqual(openai_side, anthropic_side)
        self.assertEqual(openai_side.total(), 2241)

    def test_anthropic_does_not_subtract(self):
        usage = _map_usage(
            {
                "input_tokens": 34,
                "output_tokens": 31,
                "cache_read_input_tokens": 2176,
            },
            schema="anthropic",
        )
        # 若错用 openai 公式，input 会变成 max(0, 34-2176)=0，缓存被计两次
        self.assertEqual(usage.input_tokens, 34)
        self.assertEqual(usage.total(), 2241)

    def test_anthropic_fully_cached_input_can_be_zero(self):
        usage = _map_usage(
            {"input_tokens": 0, "output_tokens": 8, "cache_read_input_tokens": 4096},
            schema="anthropic",
        )
        self.assertEqual(usage.input_tokens, 0)
        self.assertEqual(usage.total(), 4104)

    def test_anthropic_cache_creation_counted(self):
        usage = _map_usage(
            {
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 1000,
            },
            schema="anthropic",
        )
        self.assertEqual(usage.cache_write_tokens, 1000)
        self.assertEqual(usage.total(), 1015)

    def test_unknown_schema_rejected_at_config_time(self):
        with self.assertRaises(LLMError):
            make_config(usage_schema="gemini")

    def test_unknown_schema_rejected_at_mapping_time(self):
        with self.assertRaises(LLMError):
            _map_usage({"prompt_tokens": 1}, schema="gemini")

    def test_parse_response_uses_configured_schema(self):
        llm = OpenAICompatibleLLM(
            make_config(usage_schema="anthropic"), transport=FakeTransport([])
        )
        resp = llm.parse_response(
            completion(
                "ok",
                usage={
                    "input_tokens": 34,
                    "output_tokens": 31,
                    "cache_read_input_tokens": 2176,
                },
            )
        )
        self.assertEqual(resp.usage.input_tokens, 34)
        self.assertEqual(resp.usage.cache_read_tokens, 2176)

    def test_from_env_reads_schema_and_defaults_to_openai(self):
        env = {
            "UA_LLM_BASE_URL": "https://example.test/v1",
            "UA_LLM_API_KEY": "sk",
            "UA_LLM_MODEL": "m",
        }
        self.assertEqual(OpenAIConfig.from_env(env).usage_schema, "openai")
        self.assertEqual(
            OpenAIConfig.from_env({**env, "UA_LLM_USAGE_SCHEMA": "anthropic"}).usage_schema,
            "anthropic",
        )

    def test_from_env_rejects_bad_schema(self):
        env = {
            "UA_LLM_BASE_URL": "https://example.test/v1",
            "UA_LLM_API_KEY": "sk",
            "UA_LLM_MODEL": "m",
            "UA_LLM_USAGE_SCHEMA": "openai-v2",
        }
        with self.assertRaises(LLMError):
            OpenAIConfig.from_env(env)


class TestTransportPolicy(unittest.TestCase):
    def test_retry_on_500_then_success(self):
        transport = FakeTransport([(500, b"boom"), (200, completion("ok"))])
        sleeps: list[float] = []
        llm = OpenAICompatibleLLM(
            make_config(max_retries=2), transport=transport, sleep=sleeps.append
        )
        resp = llm.chat([Message(role="user", content="hi")], [])
        self.assertEqual(resp.content, "ok")
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(sleeps, [1.5])  # 第一次退避

    def test_retry_exhausted_raises_with_status(self):
        transport = FakeTransport([(503, b"a"), (503, b"b")])
        llm = OpenAICompatibleLLM(
            make_config(max_retries=1), transport=transport, sleep=lambda _: None
        )
        with self.assertRaises(LLMError) as ctx:
            llm.chat([Message(role="user", content="hi")], [])
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(len(transport.requests), 2)

    def test_4xx_is_not_retried(self):
        body = {"error": {"type": "RegionError", "message": "This model is not available in your country"}}
        transport = FakeTransport([(403, body)])
        sleeps: list[float] = []
        llm = OpenAICompatibleLLM(
            make_config(max_retries=3), transport=transport, sleep=sleeps.append
        )
        with self.assertRaises(LLMError) as ctx:
            llm.chat([Message(role="user", content="hi")], [])
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, "RegionError")
        self.assertEqual(len(transport.requests), 1)  # 只打一次
        self.assertEqual(sleeps, [])

    def test_successful_call_records_usage_and_count(self):
        transport = FakeTransport([(200, completion("ok", usage={"prompt_tokens": 7, "completion_tokens": 3}))])
        llm = OpenAICompatibleLLM(make_config(), transport=transport)
        llm.chat([Message(role="user", content="hi")], [])
        self.assertEqual(llm.call_count, 1)
        self.assertIsInstance(llm.last_usage, TokenUsage)
        self.assertEqual(llm.last_usage.total(), 10)


class Calculator:
    def __call__(self, expression: str) -> str:
        return str(eval(expression, {"__builtins__": {}}, {}))  # noqa: S307 - 测试用


def make_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="calculator",
            description="计算算术表达式",
            parameters={
                "type": "object",
                "properties": {"expression": {"type": "string"}},
                "required": ["expression"],
            },
            handler=Calculator(),
        )
    )
    return registry


class TestEndToEndWithFakeTransport(unittest.TestCase):
    """整条链路：Agent → 适配器 → 假网络 → 工具 → 再请求。"""

    def test_tool_roundtrip_and_request_key(self):
        tool_call = {
            "id": "call_42",
            "type": "function",
            "function": {"name": "calculator", "arguments": "{\"expression\": \"17*23\"}"},
        }
        transport = FakeTransport(
            [
                (200, completion(None, tool_calls=[tool_call], finish="tool_calls")),
                (200, completion("17*23=391", usage={"prompt_tokens": 120, "completion_tokens": 8})),
            ]
        )
        llm = OpenAICompatibleLLM(make_config(), transport=transport)
        agent = Agent(llm=llm, registry=make_registry(), request_key="rk-fixed")

        answer = agent.run("帮我算 17*23")

        self.assertEqual(answer, "17*23=391")
        # 两次请求都带同一个路由键（缓存黏性）
        self.assertEqual(transport.requests[0]["headers"]["x-session"], "rk-fixed")
        self.assertEqual(transport.requests[1]["headers"]["x-session"], "rk-fixed")
        # 第二次请求里必须出现配对的 tool 结果
        second = transport.requests[1]["body"]["messages"]
        self.assertEqual(second[-1]["role"], "tool")
        self.assertEqual(second[-1]["tool_call_id"], "call_42")
        self.assertEqual(second[-1]["content"], "391")

    def test_session_log_records_usage_and_finish_reason(self):
        transport = FakeTransport(
            [
                (
                    200,
                    completion(
                        "完成",
                        usage={
                            "prompt_tokens": 2000,
                            "completion_tokens": 20,
                            "prompt_tokens_details": {"cached_tokens": 1500},
                        },
                    ),
                )
            ]
        )
        llm = OpenAICompatibleLLM(make_config(), transport=transport)
        agent = Agent(llm=llm, registry=make_registry())
        agent.run("说一句话")

        assistant = [e for e in agent.session.events if e.kind == "assistant/message"][0]
        usage = assistant.payload["usage"]
        self.assertEqual(usage.cache_read_tokens, 1500)
        self.assertEqual(assistant.payload["finish_reason"], "stop")

    def test_measurement_uses_provider_usage_as_anchor(self):
        transport = FakeTransport(
            [
                (
                    200,
                    completion(
                        "完成",
                        usage={
                            "prompt_tokens": 5000,
                            "completion_tokens": 20,
                            "prompt_tokens_details": {"cached_tokens": 0},
                        },
                    ),
                )
            ]
        )
        llm = OpenAICompatibleLLM(make_config(), transport=transport)
        agent = Agent(
            llm=llm,
            registry=make_registry(),
            compaction_config=CompactionConfig(auto=False),
        )
        agent.run("说一句话")

        measurement = agent.measure_context()
        self.assertEqual(measurement.baseline_kind, "usage")
        self.assertGreaterEqual(measurement.baseline_tokens, 5000)  # 锚点是 provider 的真实数字


if __name__ == "__main__":
    unittest.main()
