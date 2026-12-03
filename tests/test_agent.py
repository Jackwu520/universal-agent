"""最小测试：验证 Phase 1（纯粹对话）和 Phase 2（工具循环）的核心行为。

运行：
    python -m unittest discover -s tests -v
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import unittest

from agent import Agent, MockLLM, ToolDefinition, ToolRegistry, ToolResult
from agent.llm import ToolCall


def make_agent() -> Agent:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="get_weather",
            description="查询天气",
            parameters={"city": {"type": "string"}},
            handler=lambda city: f"{city}晴 24 度",
        )
    )
    registry.register(
        ToolDefinition(
            name="calculator",
            description="计算",
            parameters={"expression": {"type": "string"}},
            handler=lambda expression: str(eval(expression, {"__builtins__": {}}, {})),
        )
    )
    return Agent(llm=MockLLM(), registry=registry)


class TestPhase1(unittest.TestCase):
    def test_pure_chat(self):
        agent = make_agent()
        answer = agent.run("你好")
        self.assertIn("收到", answer)
        # 日志里除消息外还有 request/header 等基础设施事件，这里只数消息事实
        self.assertEqual(len([e for e in agent.session.events if e.message is not None]), 2)


class TestPhase2(unittest.TestCase):
    def test_tool_call_weather(self):
        agent = make_agent()
        answer = agent.run("北京天气怎么样？")
        self.assertIn("晴 24 度", answer)
        roles = [m.role for m in agent.session.derive_messages()]
        self.assertIn("tool", roles)
        self.assertEqual(roles[-1], "assistant")  # 最终必须回到模型给答案

    def test_tool_call_calculator(self):
        agent = make_agent()
        answer = agent.run("计算 12*8")
        self.assertIn("96", answer)

    def test_unknown_tool_returns_error_result_not_crash(self):
        from agent import ToolExecutor

        registry = ToolRegistry()
        executor = ToolExecutor(registry)
        result = executor.execute(ToolCall(id="x", name="不存在", arguments={}))
        self.assertIsInstance(result, ToolResult)
        self.assertTrue(result.is_error)

    def test_session_persists_across_turns(self):
        agent = make_agent()
        agent.run("你好")
        first_len = len(agent.session)
        agent.run("上海天气怎么样？")
        self.assertGreater(len(agent.session), first_len)
        self.assertEqual(agent.session.derive_messages()[0].role, "user")  # Session 只存事实


if __name__ == "__main__":
    unittest.main()
