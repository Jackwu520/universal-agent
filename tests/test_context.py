"""Phase 3 测试：Context 是每步组装的视图，Session 是不被改写的记录。

运行：
    python -m unittest discover -s tests -v
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import unittest

from agent import Agent, Context, ContextBuilder, MockLLM, ToolDefinition, ToolRegistry
from agent.llm import Message


class TestContextBuilder(unittest.TestCase):
    def test_build_returns_context_with_system_tool_specs(self):
        builder = ContextBuilder(system_prompt="你是助手")
        session = [Message(role="user", content="你好")]
        specs = [{"name": "get_weather", "description": "查天气", "parameters": {}}]

        context = builder.build(session, specs)

        self.assertIsInstance(context, Context)
        self.assertEqual(context.messages[0].role, "system")
        self.assertEqual(context.messages[0].content, "你是助手")
        self.assertEqual(context.messages[-1].content, "你好")
        self.assertEqual(context.tools, specs)

    def test_build_does_not_mutate_session(self):
        """Context 是视图：build 不能往 Session 里写 system 或运行时提示。"""
        builder = ContextBuilder(system_prompt="你是助手")
        session = [Message(role="user", content="你好")]
        before = len(session)

        context = builder.build(session, [], runtime_notes=["当前时间：8 点"])

        self.assertEqual(len(session), before)  # Session 没变
        self.assertTrue(any("运行时上下文" in m.content for m in context.messages))  # 提示进了 Context

    def test_runtime_notes_go_last_so_prefix_stays_stable(self):
        """运行时提示必须在**末尾**，不能插在历史中间。

        这条测试的前一版断言的是相反的行为（插在 system 之后）。
        改它不是因为断言写错了，是因为那个设计会毁掉前缀缓存：
        提示每轮都在变，插在中间等于从那条开始后面的字节全部作废。
        放在末尾则它后面没有内容，变它不影响任何已有前缀。
        """
        builder = ContextBuilder(system_prompt="S")
        session = [
            Message(role="user", content="查天气"),
            Message(role="tool", content="晴天"),
        ]
        context = builder.build(session, [], runtime_notes=["提示"])

        roles = [m.role for m in context.messages]
        self.assertEqual(roles, ["system", "user", "tool", "user"])
        self.assertEqual(context.messages[-1].content, "[运行时上下文] 提示")

    def test_no_runtime_notes_keeps_history_untouched(self):
        """不传提示时，Context 就是 system + 原样历史，一个字节都不多。"""
        builder = ContextBuilder(system_prompt="S")
        session = [Message(role="user", content="你好")]
        context = builder.build(session, [])
        self.assertEqual([m.role for m in context.messages], ["system", "user"])


class TestAgentWithContext(unittest.TestCase):
    def test_agent_uses_context_builder_and_session_has_no_system(self):
        registry = ToolRegistry()
        agent = Agent(llm=MockLLM(), registry=registry, system_prompt="规则A")

        answer = agent.run("你好")

        self.assertIn("收到", answer)
        self.assertEqual(agent.session.derive_messages()[0].role, "user")  # system 不在投影里
        self.assertNotIn("规则A", [m.content for m in agent.session.derive_messages()])
        self.assertEqual(agent.context_builder.system_prompt, "规则A")  # 在 builder 里

    def test_custom_context_builder_injected(self):
        registry = ToolRegistry()
        builder = ContextBuilder(system_prompt="自定义规则")
        agent = Agent(llm=MockLLM(), registry=registry, context_builder=builder)

        agent.run("你好")

        self.assertIs(agent.context_builder, builder)

    def test_tool_loop_still_works_through_context(self):
        """Context 改动不能破坏已验证的 Phase 2 闭环。"""
        registry = ToolRegistry()
        registry.register(
            ToolDefinition(
                name="get_weather",
                description="查天气",
                parameters={"city": {"type": "string"}},
                handler=lambda city: f"{city}晴",
            )
        )
        agent = Agent(llm=MockLLM(), registry=registry)

        answer = agent.run("北京天气怎么样？")

        self.assertIn("北京晴", answer)
        self.assertEqual([m.role for m in agent.session.derive_messages()][-1], "assistant")


if __name__ == "__main__":
    unittest.main()
