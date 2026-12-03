"""Phase 6 测试：token 估算 + 锚点/增量记账 + 压缩后的压力下降。

对应 Harness packages/llm/token-meter：
- estimate.ts 的固定密度启发式（4 字符/token、块开销 4、角色开销 4）
- surface-fold.ts 的 plan/commit 有符号增量
- index.ts measure() 的 usage 锚点 + 只估算锚点之后的 delta
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import unittest

from agent import (
    Agent,
    MockLLM,
    Session,
    TokenMeter,
    TokenUsage,
    ToolDefinition,
    ToolRegistry,
    estimate_message,
    estimate_tools_tokens,
)
from agent.llm import LLMResponse, Message, ToolCall
from agent.request import CallConfig, canonical_header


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


class FakeUsageLLM:
    """每次调用都回报一个较大的 usage，用来验证 usage 锚点路径。"""

    def __init__(self, usage: TokenUsage) -> None:
        self.usage = usage
        self.calls = 0

    def chat(self, messages, tools, request_key=None):
        self.calls += 1
        return LLMResponse(content=f"回答{self.calls}", usage=self.usage)


class TestEstimate(unittest.TestCase):
    def test_text_density_and_overheads(self):
        # "你好" = 2 字符 → ceil(2/4)=1，+块开销 4，+角色开销 4 = 9
        self.assertEqual(estimate_message(Message(role="user", content="你好")), 9)
        # "hello world" = 11 字符 → ceil(11/4)=3，+4+4 = 11
        self.assertEqual(estimate_message(Message(role="user", content="hello world")), 11)

    def test_empty_message_only_pays_role_overhead(self):
        self.assertEqual(estimate_message(Message(role="assistant", content="")), 4)

    def test_system_message_has_no_block_overhead(self):
        # "你是助手" = 4 字符 → 1 + 角色开销 4 = 5（无块开销）
        self.assertEqual(estimate_message(Message(role="system", content="你是助手")), 5)
        self.assertEqual(estimate_message(Message(role="system", content="")), 0)

    def test_tool_call_costs_more_than_plain_text(self):
        plain = Message(role="assistant", content="")
        with_call = Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="c1", name="get_weather", arguments={"city": "北京"})],
        )
        self.assertGreater(estimate_message(with_call), estimate_message(plain))

    def test_tools_tokens(self):
        header = canonical_header(
            CallConfig(), [{"name": "get_weather", "description": "查天气", "parameters": {}}]
        )
        self.assertGreater(estimate_tools_tokens(header), 0)
        self.assertEqual(estimate_tools_tokens(canonical_header(CallConfig(), [])), 0)
        self.assertEqual(estimate_tools_tokens(None), 0)


class TestMeasureWithoutUsage(unittest.TestCase):
    def test_estimated_baseline_and_zero_delta(self):
        agent = Agent(llm=MockLLM(), registry=weather_registry())
        agent.run("你好")

        m = agent.last_measurement
        self.assertIsNotNone(m)
        assert m is not None
        self.assertEqual(m.baseline_kind, "estimated")  # mock 没有 usage
        self.assertEqual(m.surface_delta_tokens, 0)
        self.assertGreater(m.total_tokens, 0)
        self.assertEqual(m.total_tokens, m.baseline_tokens)
        # 注意：last_measurement 是"请求发出前"的压力；事后视角用 measure_context()
        self.assertGreater(agent.measure_context().total_tokens, 0)

    def test_empty_session_measures_none(self):
        m = TokenMeter().measure(Session())
        self.assertEqual(m.total_tokens, 0)
        self.assertEqual(m.baseline_kind, "none")


class TestUsageAnchor(unittest.TestCase):
    def test_usage_becomes_baseline_when_large_enough(self):
        agent = Agent(
            llm=FakeUsageLLM(TokenUsage(input_tokens=1000, output_tokens=10)),
            registry=weather_registry(),
        )
        agent.run("你好")

        m = agent.measure_context()
        self.assertTrue(m.baseline_is_provider)
        self.assertEqual(m.baseline_tokens, 1010)

    def test_delta_covers_changes_since_last_call(self):
        """锚点随每次 assistant 消息前移：delta 衡量"上次调用之后发生了什么"。

        这正是 provider usage 覆盖不到的区间：新用户输入、工具结果、压缩。
        """
        agent = Agent(
            llm=FakeUsageLLM(TokenUsage(input_tokens=1000, output_tokens=10)),
            registry=weather_registry(),
        )
        agent.run("你好")
        first = agent.measure_context()
        self.assertEqual(first.surface_delta_tokens, 0)  # 刚调用完，无增量

        agent.session.append_user("再说一句")  # 新输入，尚未发给模型
        second = agent.measure_context()
        self.assertEqual(second.baseline_kind, "usage")     # 锚点仍是上次 usage
        self.assertGreater(second.surface_delta_tokens, 0)  # 新增输入 → 正增量
        self.assertGreater(second.total_tokens, first.total_tokens)

    def test_usage_recorded_in_log_is_replayable(self):
        """用量必须能从日志重放：新 meter 对同一日志应得到同样结果。"""
        agent = Agent(
            llm=FakeUsageLLM(TokenUsage(input_tokens=800, output_tokens=20)),
            registry=weather_registry(),
        )
        agent.run("你好")
        original = agent.measure_context()

        replayed = TokenMeter().measure(agent.session)
        self.assertEqual(replayed.baseline_kind, original.baseline_kind)
        self.assertEqual(replayed.baseline_tokens, original.baseline_tokens)
        self.assertEqual(replayed.total_tokens, original.total_tokens)
        # usage 真的进了日志，而不是只存在内存里
        usages = [e.payload["usage"] for e in agent.session.events if e.payload and "usage" in e.payload]
        self.assertEqual(len(usages), 1)

    def test_small_usage_is_rejected_in_favor_of_estimate(self):
        """provider usage 小于完整启发式价格时不能当锚点（否则增量会算歪）。"""
        agent = Agent(
            llm=FakeUsageLLM(TokenUsage(input_tokens=1, output_tokens=1)),
            registry=weather_registry(),
        )
        agent.run("你好")
        m = agent.last_measurement
        assert m is not None
        self.assertEqual(m.baseline_kind, "estimated")


class TestCompactionDelta(unittest.TestCase):
    def _agent_with_history(self) -> Agent:
        agent = Agent(llm=MockLLM(), registry=weather_registry())
        agent.run("第一轮问题")
        agent.run("第二轮问题")
        return agent

    def test_compaction_makes_delta_negative(self):
        agent = self._agent_with_history()
        before = agent.measure_context()

        seqs = agent.session.message_event_seqs()
        agent.session.append_summary_with_replace("（摘要）", seqs[0], seqs[1])
        m = agent.meter.measure(agent.session)

        self.assertLess(m.surface_delta_tokens, 0)   # 遮蔽多于摘要 → 负增量
        self.assertLess(m.total_tokens, before.total_tokens)

    def test_surface_tokens_shrink_after_compaction(self):
        agent = self._agent_with_history()
        meter = agent.meter
        before = meter.measure(agent.session).surface_tokens
        seqs = agent.session.message_event_seqs()
        agent.session.append_summary_with_replace("（摘要）", seqs[0], seqs[1])
        after = meter.measure(agent.session).surface_tokens
        self.assertLess(after, before)


class TestHeaderChangeReprices(unittest.TestCase):
    def test_tool_change_invalidates_anchor(self):
        agent = Agent(
            llm=FakeUsageLLM(TokenUsage(input_tokens=1000, output_tokens=10)),
            registry=weather_registry(),
        )
        agent.run("你好")
        self.assertEqual(agent.measure_context().baseline_kind, "usage")

        agent.registry.register(
            ToolDefinition(
                name="calculator",
                description="计算",
                parameters={"expression": {"type": "string"}},
                handler=lambda expression: "42",
            )
        )
        agent.run("你好")
        # 关键看"请求发出前"的那次测量：锚点属于旧 header，必须失效
        pre_call = agent.last_measurement
        assert pre_call is not None
        self.assertEqual(pre_call.baseline_kind, "estimated")
        self.assertEqual(pre_call.surface_delta_tokens, 0)
        # 调用完成后锚点已经换到新 header，所以事后视角又回到 usage
        self.assertEqual(agent.measure_context().baseline_kind, "usage")


class TestBreakdown(unittest.TestCase):
    def test_breakdown_composition(self):
        agent = Agent(llm=MockLLM(), registry=weather_registry())
        agent.run("你好")
        b = agent.meter.breakdown(agent.session, system_prompt="你是助手")
        self.assertEqual(b.system_tokens, 5)      # 4 字符 + 角色开销
        self.assertGreater(b.tools_tokens, 0)     # 工具 schema 被计价
        self.assertGreater(b.message_tokens, 0)   # 消息被计价

    def test_compaction_reduces_message_tokens(self):
        agent = Agent(llm=MockLLM(), registry=weather_registry())
        agent.run("第一轮问题")
        agent.run("第二轮问题")
        before = agent.meter.breakdown(agent.session, system_prompt="S").message_tokens
        seqs = agent.session.message_event_seqs()
        agent.session.append_summary_with_replace("（摘要）", seqs[0], seqs[1])
        after = agent.meter.breakdown(agent.session, system_prompt="S").message_tokens
        self.assertLess(after, before)


if __name__ == "__main__":
    unittest.main()
