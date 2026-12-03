"""Phase 5 测试：request/header 快照 + canonical + series + 前缀稳定性。

对应 Harness 的三个真实行为（源码：core/session/src/request-header.ts、
core/agent-loop/src/agent.ts buildRequest()）：
1. header 不变就不重复写日志（request-freeze）
2. 工具/配置变化 → reason='change'，开新 series
3. 视图被压缩（surface 变化）→ header 不变但 reason='series'
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import unittest

from agent import (
    Agent,
    CallConfig,
    MockLLM,
    RequestContext,
    Session,
    ToolDefinition,
    ToolRegistry,
    canonical_header,
    fold_request_header,
    header_equals,
    message_prefix_keys,
    prefix_fingerprint,
    series_boundaries,
    shared_prefix_len,
)
from agent.llm import Message


def weather_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="get_weather",
            description="查天气",
            parameters={"city": {"type": "string"}},
            handler=lambda city: f"{city}晴",
        )
    )
    return registry


def header_events(agent: Agent):
    return [e for e in agent.session.events if e.kind == "request/header"]


class TestCanonicalHeader(unittest.TestCase):
    def test_empty_tools_become_absent_field(self):
        h = canonical_header(CallConfig(), [])
        self.assertEqual(h.tools, ())  # 空列表规范化成"省略"，避免伪变更

    def test_tool_order_is_preserved(self):
        a = {"name": "a", "description": "", "parameters": {}}
        b = {"name": "b", "description": "", "parameters": {}}
        self.assertEqual(canonical_header(CallConfig(), [a, b]).tools, (a, b))
        self.assertNotEqual(
            canonical_header(CallConfig(), [a, b]), canonical_header(CallConfig(), [b, a])
        )

    def test_header_equals_field_wise(self):
        h1 = canonical_header(CallConfig(model="m1"), [])
        h2 = canonical_header(CallConfig(model="m1"), [])
        h3 = canonical_header(CallConfig(model="m1", temperature=0.2), [])
        self.assertTrue(header_equals(h1, h2))
        self.assertFalse(header_equals(h1, h3))  # 采样参数变了也是变


class TestFoldRequestHeader(unittest.TestCase):
    def test_fold_without_events_returns_none(self):
        self.assertIsNone(fold_request_header([]))

    def test_fold_takes_latest_header(self):
        s = Session()
        h1 = canonical_header(CallConfig(model="m1"), [])
        h2 = canonical_header(CallConfig(model="m2"), [])
        s.append_request_header(h1, "initial", starts_series=True)
        s.append_request_header(h2, "change", starts_series=True)
        self.assertEqual(s.request_header(), h2)
        # 纯离线重建：只给日志也能算出当前 header
        self.assertEqual(fold_request_header(s.events), h2)

    def test_incremental_fold_matches_full_fold(self):
        s = Session()
        h1 = canonical_header(CallConfig(model="m1"), [])
        h2 = canonical_header(CallConfig(model="m2"), [])
        s.append_request_header(h1, "initial")
        s.append_user("hi")
        self.assertEqual(s.request_header(), h1)
        s.append_request_header(h2, "change")
        self.assertEqual(s.request_header(), h2)
        self.assertEqual(s.request_header(), fold_request_header(s.events))


class TestSeriesBoundaries(unittest.TestCase):
    def test_series_boundaries_listed_with_reasons(self):
        s = Session()
        h = canonical_header(CallConfig(), [])
        s.append_request_header(h, "initial", starts_series=True)
        s.append_request_header(h, "change", starts_series=True)
        bounds = series_boundaries(s.events)
        self.assertEqual([b.reason for b in bounds], ["initial", "change"])
        self.assertTrue(all(b.starts_series for b in bounds))


class TestAgentRequestHeader(unittest.TestCase):
    def test_pure_chat_logs_one_header_initial(self):
        agent = Agent(llm=MockLLM(), registry=weather_registry())
        agent.run("你好")

        events = header_events(agent)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["reason"], "initial")
        self.assertTrue(events[0].payload["starts_series"])

    def test_multi_step_tool_loop_does_not_relog_header(self):
        """同一 Turn 内多 step：header 没变，就不该重复写日志（request-freeze）。"""
        agent = Agent(llm=MockLLM(), registry=weather_registry())
        agent.run("北京天气怎么样？")  # 内部至少 2 个 step

        self.assertEqual(len(header_events(agent)), 1)

    def test_tool_registry_change_logs_change_and_new_series(self):
        agent = Agent(llm=MockLLM(), registry=weather_registry())
        agent.run("你好")

        agent.registry.register(
            ToolDefinition(
                name="calculator",
                description="计算",
                parameters={"expression": {"type": "string"}},
                handler=lambda expression: "42",
            )
        )
        agent.run("你好")

        events = header_events(agent)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[1].payload["reason"], "change")
        self.assertTrue(events[1].payload["starts_series"])

    def test_compaction_forces_series_without_header_change(self):
        """surface 变了（压缩遮蔽）：header 相同，但必须开新 series。"""
        agent = Agent(llm=MockLLM(), registry=weather_registry())
        agent.run("你好")
        agent.run("北京天气怎么样？")

        before = agent.session.request_header()
        agent.session.append_summary_with_replace("（摘要）", 0, 1)
        agent.run("你好")

        events = header_events(agent)
        self.assertEqual(events[-1].payload["reason"], "series")
        self.assertTrue(events[-1].payload["starts_series"])  # series 即边界
        self.assertTrue(header_equals(events[-1].payload["header"], before))

    def test_system_prompt_change_logs_context_and_series(self):
        agent = Agent(llm=MockLLM(), registry=weather_registry())
        agent.run("你好")
        self.assertIsNotNone(agent.session.request_context())

        agent.context_builder.system_prompt = "你是一个刻薄的助手。"
        agent.run("你好")

        events = header_events(agent)
        self.assertEqual(events[-1].payload["reason"], "series")
        contexts = [e for e in agent.session.events if e.kind == "request/context"]
        self.assertEqual(len(contexts), 2)  # 初始一次 + system 变化一次

    def test_resume_existing_session_logs_resume(self):
        agent1 = Agent(llm=MockLLM(), registry=weather_registry())
        agent1.run("你好")

        # 用同一份日志新建 Agent（模拟 resume）
        agent2 = Agent(llm=MockLLM(), registry=weather_registry(), session=agent1.session)
        agent2.run("继续")

        events = header_events(agent2)
        self.assertEqual(events[-1].payload["reason"], "resume")
        self.assertTrue(events[-1].payload["starts_series"])

    def test_request_events_do_not_leak_into_model_view(self):
        agent = Agent(llm=MockLLM(), registry=weather_registry())
        agent.run("你好")
        contents = [m.content for m in agent.session.derive_messages()]
        self.assertNotIn("initial", contents)
        self.assertTrue(all(m.role in {"user", "assistant", "tool"} for m in agent.session.derive_messages()))


class TestPrefixStability(unittest.TestCase):
    """缓存命中的真实条件：旧消息的字节序列不变，只有尾部增长。"""

    def test_appending_messages_keeps_prefix_keys_identical(self):
        base = [Message(role="user", content="第一问"), Message(role="assistant", content="第一答")]
        extended = base + [Message(role="user", content="第二问")]
        kb, ke = message_prefix_keys(base), message_prefix_keys(extended)
        self.assertEqual(ke[: len(kb)], kb)  # 前缀逐字节相同

    def test_shared_prefix_len(self):
        base = [Message(role="user", content="a"), Message(role="assistant", content="b")]
        extended = base + [Message(role="user", content="c")]
        self.assertEqual(shared_prefix_len(base, extended), 2)
        changed = [Message(role="user", content="a"), Message(role="assistant", content="B!")]
        self.assertEqual(shared_prefix_len(base, changed), 1)

    def test_prefix_fingerprint_sensitive_to_any_byte_change(self):
        a = [Message(role="user", content="你好")]
        b = [Message(role="user", content="你好！")]
        self.assertEqual(prefix_fingerprint(a, []), prefix_fingerprint(list(a), []))
        self.assertNotEqual(prefix_fingerprint(a, []), prefix_fingerprint(b, []))


class TestRequestContextShape(unittest.TestCase):
    def test_context_records_provider_model_and_system_hash(self):
        agent = Agent(llm=MockLLM(), registry=weather_registry(), call_config=CallConfig(provider="p", model="m"))
        agent.run("你好")
        ctx = agent.session.request_context()
        self.assertIsInstance(ctx, RequestContext)
        self.assertEqual((ctx.provider, ctx.model), ("p", "m"))
        self.assertEqual(len(ctx.system_prompt_hash), 12)


if __name__ == "__main__":
    unittest.main()
