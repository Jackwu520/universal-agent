"""Phase 4 测试：Session 是 append-only 事件日志，derive_messages 是纯投影。

守住三条不变式：
1. 日志只追加：任何写入都新增事件，已有事件永不被修改。
2. 投影是纯函数：不改日志、可重复调用、结果一致。
3. replace 遮蔽不删日志：被遮蔽的事件仍在日志里（可回放），
   只是模型视图里消失；摘要出现在被替换区间的起点位置。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import unittest

from agent import Agent, MockLLM, ReplaceOp, Session, SessionEvent, ToolDefinition, ToolRegistry
from agent.llm import LLMResponse, ToolCall


class TestAppendOnly(unittest.TestCase):
    def test_append_assigns_incremental_seq(self):
        s = Session()
        e0 = s.append_user("你好")
        e1 = s.append_assistant(LLMResponse(content="嗨"))
        self.assertEqual(e0.seq, 0)
        self.assertEqual(e1.seq, 1)
        self.assertEqual([e.kind for e in s.events], ["user/message", "assistant/message"])

    def test_events_are_frozen(self):
        """事件是不可变的：追加之后改不了（数据层面保证 append-only）。"""
        s = Session()
        ev = s.append_user("你好")
        with self.assertRaises(Exception):
            ev.kind = "hacked"  # type: ignore[misc] frozen dataclass 会抛 FrozenInstanceError

    def test_tool_call_and_result_are_separate_facts(self):
        s = Session()
        call = ToolCall(id="c1", name="get_weather", arguments={"city": "北京"})
        s.append_tool_call(call)
        s.append_tool_result(call, "北京晴")
        kinds = [e.kind for e in s.events]
        self.assertEqual(kinds, ["tool/call", "tool/result"])
        self.assertIsNone(s.events[0].message)  # tool/call 只有意图，没有消息体
        self.assertEqual(s.events[1].message.tool_call_id, "c1")  # type: ignore[union-attr]


class TestProjection(unittest.TestCase):
    def test_derive_projects_all_kinds_in_order(self):
        s = Session()
        s.append_user("查天气")
        call = ToolCall(id="c1", name="get_weather", arguments={})
        s.append_tool_call(call)
        s.append_tool_result(call, "北京晴")
        s.append_assistant(LLMResponse(content="北京今天晴"))

        messages = s.derive_messages()
        self.assertEqual([m.role for m in messages], ["user", "tool", "assistant"])
        self.assertEqual(messages[1].tool_call_id, "c1")

    def test_tool_call_event_not_projected_into_messages(self):
        """tool/call 是执行事实不是模型消息：模型视图里不出现（模型已通过
        assistant 消息的 tool_calls 知道自己请求过什么）。"""
        s = Session()
        s.append_user("hi")
        s.append_tool_call(ToolCall(id="x", name="t", arguments={}))
        self.assertEqual(len(s.derive_messages()), 1)

    def test_derive_is_pure_repeated_calls_same_result(self):
        s = Session()
        s.append_user("你好")
        s.append_assistant(LLMResponse(content="嗨"))
        before = len(s.events)
        first = s.derive_messages()
        second = s.derive_messages()
        self.assertEqual(first, second)
        self.assertEqual(len(s.events), before)  # 投影不改日志

    def test_derive_does_not_mutate_event(self):
        s = Session()
        ev = s.append_user("你好")
        s.derive_messages()
        self.assertEqual(ev.kind, "user/message")
        self.assertEqual(ev.message.content, "你好")  # type: ignore[union-attr]


class TestReplaceShadowing(unittest.TestCase):
    """这是 compaction 的地基：遮蔽而非删除。"""

    def _build_long_history(self) -> Session:
        s = Session()
        s.append_user("第一轮问题")          # seq 0
        s.append_assistant(LLMResponse(content="第一轮回答"))  # seq 1
        s.append_user("第二轮问题")          # seq 2
        s.append_assistant(LLMResponse(content="第二轮回答"))  # seq 3
        return s

    def test_replace_hides_range_and_places_summary_at_start(self):
        s = self._build_long_history()
        # 压缩 seq 0-1（第一轮），摘要在日志末尾追加
        s.append_summary_with_replace("（摘要：第一轮讨论了天气）", start_seq=0, end_seq=1)

        messages = s.derive_messages()
        contents = [m.content for m in messages]
        # 摘要出现在第一轮的位置，第一轮原文消失，第二轮保留
        self.assertEqual(
            contents,
            ["（摘要：第一轮讨论了天气）", "第二轮问题", "第二轮回答"],
        )

    def test_replace_does_not_delete_log_events(self):
        s = self._build_long_history()
        log_before = list(s.events)
        s.append_summary_with_replace("摘要", start_seq=0, end_seq=1)

        # 一次压缩写 4 条事件（start / summary / user-message(replace) / end），
        # 与 Harness 的完整事务一致；无论几条，关键是**只增不减**
        self.assertEqual(len(s.events), len(log_before) + 4)
        self.assertEqual(s.events[0].message.content, "第一轮问题")  # type: ignore[union-attr]
        self.assertEqual(s.events[1].message.content, "第一轮回答")  # type: ignore[union-attr]
        # 原事件仍然可以完整回放（这就是 replay/审计 的依据）
        self.assertIn("第一轮回答", [e.message.content for e in s.events if e.message])

    def test_visible_seq_set_reflects_shadowing(self):
        s = self._build_long_history()
        s.append_summary_with_replace("摘要", start_seq=0, end_seq=1)
        visible = s.visible_seq_set()
        # 0/1 被遮蔽；2/3 是第二轮原文；6 是承载摘要的那条 user/message。
        # 4(start)、5(summary)、7(end) 是 log-only 审计事件，不在模型视图里。
        self.assertEqual(visible, {2, 3, 6})

    def test_multiple_replaces(self):
        s = self._build_long_history()
        s.append_user("第三轮问题")                                  # seq 4
        s.append_summary_with_replace("（摘要A：第一轮）", 0, 1)       # seq 5
        s.append_summary_with_replace("（摘要B：第二轮）", 2, 3)       # seq 6

        contents = [m.content for m in s.derive_messages()]
        self.assertEqual(
            contents,
            ["（摘要A：第一轮）", "（摘要B：第二轮）", "第三轮问题"],
        )

    def test_replace_can_shadow_an_earlier_summary(self):
        """压缩可以嵌套：新一轮压缩把旧摘要也遮蔽掉（模拟持续压缩）。"""
        s = self._build_long_history()
        s.append_summary_with_replace("（摘要A）", 0, 1)              # seq 4
        s.append_user("第三轮问题")                                   # seq 5
        # 第二次压缩：把 seq 0..3（含摘要A在的区间引用的原文）+ 摘要A 本身全遮蔽
        s.append_summary_with_replace("（摘要B：涵盖第一二轮）", 0, 4)  # seq 6

        contents = [m.content for m in s.derive_messages()]
        self.assertEqual(
            contents,
            ["（摘要B：涵盖第一二轮）", "第三轮问题"],
        )


class TestAgentUsesSessionLog(unittest.TestCase):
    def _agent(self) -> Agent:
        registry = ToolRegistry()
        registry.register(
            ToolDefinition(
                name="get_weather",
                description="查天气",
                parameters={"city": {"type": "string"}},
                handler=lambda city: f"{city}晴",
            )
        )
        return Agent(llm=MockLLM(), registry=registry)

    def test_agent_run_appends_full_fact_chain(self):
        agent = self._agent()
        agent.run("北京天气怎么样？")
        # 只看"消息/执行"事实链。request/header 是基础设施事件，
        # turn/step 是生命周期事件（Phase 11）——两者各自由专门的测试守住。
        infra = ("request/", "turn/", "step/")
        kinds = [e.kind for e in agent.session.events if not e.kind.startswith(infra)]
        # user → assistant(带tool_calls) → tool/call → tool/result → assistant(最终)
        self.assertEqual(
            kinds,
            ["user/message", "assistant/message", "tool/call", "tool/result", "assistant/message"],
        )

    def test_derived_view_matches_old_session_semantics(self):
        """投影结果与 Phase 2 时代的 list[Message] 语义一致：不破坏已验证闭环。"""
        agent = self._agent()
        answer = agent.run("北京天气怎么样？")
        messages = agent.session.derive_messages()
        self.assertIn("北京晴", answer)
        self.assertEqual([m.role for m in messages], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(messages[-1].role, "assistant")


if __name__ == "__main__":
    unittest.main()
