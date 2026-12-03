"""Phase 11 测试：Turn / Step 生命周期、结束原因、按轮聚合用量。

对应 Harness packages/core/agent-loop/src/agent.ts 的 turn()：
    turn/start → [step/start → 请求与工具 → step/end] × N → turn/end

这一层不产生任何模型可见内容（事件都不带 message），所以它守的
不是"模型看到什么"，而是"日志能不能回答审计问题"：
    这一轮怎么结束的？几步？花了多少？中途崩了没有？
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import json
import unittest

from agent import Agent, Session, TokenMeter, ToolDefinition, ToolRegistry
from agent.llm import LLMResponse, TokenUsage, ToolCall
from agent.turn import (
    TurnEnd,
    TurnEndKind,
    TurnTruncated,
    TurnUsage,
    accumulate_turn_usage,
    classify_finish,
    sticky_merge,
)


class ScriptedLLM:
    """按脚本依次返回响应；脚本项可以是异常，用来测失败路径。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.requests = []

    def chat(self, messages, tools, request_key=None):
        self.calls += 1
        self.requests.append(list(messages))
        if not self.script:
            raise AssertionError("脚本已用完，但 Agent 又请求了一次")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(
        ToolDefinition(
            name="get_weather",
            description="查天气",
            parameters={"city": {"type": "string"}},
            handler=lambda city: f"{city}晴",
        )
    )
    return reg


def text(content="好了", usage=None, finish=None):
    return LLMResponse(content=content, usage=usage, finish_reason=finish)


def calls_tool(call_id="c1", content="", usage=None, finish="tool_calls"):
    return LLMResponse(
        content=content,
        tool_calls=[ToolCall(id=call_id, name="get_weather", arguments={"city": "北京"})],
        usage=usage,
        finish_reason=finish,
    )


def lifecycle(agent):
    """只看生命周期事件，按 seq 顺序。"""
    return [e.kind for e in agent.session.events if e.kind.startswith(("turn/", "step/"))]


class TestLifecycle(unittest.TestCase):
    def test_single_step_turn(self):
        agent = Agent(llm=ScriptedLLM([text("你好")]), registry=registry())
        answer = agent.run("嗨")

        self.assertEqual(answer, "你好")
        self.assertEqual(
            lifecycle(agent), ["turn/start", "step/start", "step/end", "turn/end"]
        )

    def test_tool_roundtrip_adds_a_step(self):
        agent = Agent(
            llm=ScriptedLLM([calls_tool("c1"), text("北京晴")]), registry=registry()
        )
        agent.run("北京天气")

        self.assertEqual(
            lifecycle(agent),
            [
                "turn/start",
                "step/start",
                "step/end",
                "step/start",
                "step/end",
                "turn/end",
            ],
        )

    def test_turn_starts_first_and_ends_last(self):
        agent = Agent(llm=ScriptedLLM([text()]), registry=registry())
        agent.run("嗨")
        kinds = [e.kind for e in agent.session.events]
        self.assertEqual(kinds[0], "turn/start")
        self.assertEqual(kinds[-1], "turn/end")

    def test_step_numbers_restart_each_turn(self):
        agent = Agent(
            llm=ScriptedLLM([calls_tool("c1"), text("一"), text("二")]), registry=registry()
        )
        agent.run("第一轮")
        agent.run("第二轮")

        steps = [
            e.payload["step"]
            for e in agent.session.events
            if e.kind == "step/start"
        ]
        # 第一轮两步、第二轮一步 —— 编号在每轮重新从 1 开始
        self.assertEqual(steps, [1, 2, 1])

    def test_turn_numbers_are_sequential(self):
        agent = Agent(llm=ScriptedLLM([text("一"), text("二")]), registry=registry())
        agent.run("第一轮")
        agent.run("第二轮")

        turns = [
            e.payload["turn"] for e in agent.session.events if e.kind == "turn/start"
        ]
        self.assertEqual(turns, [1, 2])
        self.assertEqual(agent.session.next_turn(), 3)


class TestEndReason(unittest.TestCase):
    def test_completed(self):
        agent = Agent(llm=ScriptedLLM([text()]), registry=registry())
        agent.run("嗨")
        end = agent.session.turn_ends()[1]
        self.assertIs(end.kind, TurnEndKind.COMPLETED)
        self.assertTrue(end.ok)

    def test_length_becomes_max_tokens(self):
        """finish_reason=length 是"被切断"的唯一证据，必须落进日志。"""
        agent = Agent(
            llm=ScriptedLLM([text("说到一半", finish="length")]), registry=registry()
        )
        agent.run("讲个长故事")

        end = agent.session.turn_ends()[1]
        self.assertIs(end.kind, TurnEndKind.MAX_TOKENS)
        self.assertFalse(end.ok)
        self.assertIn("length", end.detail)

    def test_max_tokens_is_sticky(self):
        """一步被切断之后，后续步骤正常收尾也不能把结论改成"一切正常"。"""
        agent = Agent(
            llm=ScriptedLLM([calls_tool("c1", finish="length"), text("收尾了")]),
            registry=registry(),
        )
        agent.run("做点事")

        end = agent.session.turn_ends()[1]
        self.assertIs(end.kind, TurnEndKind.MAX_TOKENS)

    def test_max_steps_raises_truncated(self):
        agent = Agent(
            llm=ScriptedLLM([calls_tool("c1", content="先查一下"), calls_tool("c2", content="再查一次")]),
            registry=registry(),
            max_steps=2,
        )
        with self.assertRaises(TurnTruncated) as ctx:
            agent.run("一直查")

        exc = ctx.exception
        self.assertEqual(exc.turn, 1)
        self.assertEqual(exc.max_steps, 2)
        self.assertEqual(exc.content, "再查一次")

        end = agent.session.turn_ends()[1]
        self.assertIs(end.kind, TurnEndKind.MAX_STEPS)
        self.assertIn("仍在请求工具", end.detail)

    def test_truncated_turn_leaves_no_dangling_tool_call(self):
        """截断也必须把工具结果配平，否则下一次请求会被 provider 拒绝。"""
        agent = Agent(
            llm=ScriptedLLM([calls_tool("c1"), calls_tool("c2")]),
            registry=registry(),
            max_steps=2,
        )
        with self.assertRaises(TurnTruncated):
            agent.run("一直查")

        messages = agent.session.derive_messages()
        wanted = {c.id for m in messages if m.role == "assistant" for c in m.tool_calls}
        got = {m.tool_call_id for m in messages if m.role == "tool"}
        self.assertEqual(wanted, got)

    def test_error_is_recorded_and_propagated(self):
        agent = Agent(
            llm=ScriptedLLM([RuntimeError("网络断了")]), registry=registry()
        )
        with self.assertRaises(RuntimeError):
            agent.run("嗨")

        end = agent.session.turn_ends()[1]
        self.assertIs(end.kind, TurnEndKind.ERROR)
        self.assertIn("网络断了", end.failure)

    def test_step_end_is_written_even_when_step_fails(self):
        """step/start 与 step/end 必须成对，否则日志里会留下开放区间。"""
        agent = Agent(llm=ScriptedLLM([RuntimeError("boom")]), registry=registry())
        with self.assertRaises(RuntimeError):
            agent.run("嗨")

        starts = [e for e in agent.session.events if e.kind == "step/start"]
        ends = [e for e in agent.session.events if e.kind == "step/end"]
        self.assertEqual(len(starts), len(ends))
        self.assertEqual(ends[-1].payload["reason"]["kind"], "error")


class TestTurnUsage(unittest.TestCase):
    def test_aggregates_across_steps(self):
        agent = Agent(
            llm=ScriptedLLM(
                [
                    calls_tool("c1", usage=TokenUsage(input_tokens=100, output_tokens=10)),
                    text("好了", usage=TokenUsage(input_tokens=200, output_tokens=20)),
                ]
            ),
            registry=registry(),
        )
        agent.run("北京天气")

        usage = agent.session.turn_usage(1)
        self.assertEqual(usage.steps, 2)
        self.assertEqual(usage.tokens.input_tokens, 300)
        self.assertEqual(usage.tokens.output_tokens, 30)
        self.assertEqual(usage.total(), 330)

    def test_written_into_turn_end_payload(self):
        agent = Agent(
            llm=ScriptedLLM([text("好了", usage=TokenUsage(input_tokens=50, output_tokens=5))]),
            registry=registry(),
        )
        agent.run("嗨")

        turn_end = [e for e in agent.session.events if e.kind == "turn/end"][-1]
        # 键叫 turn_usage，不能叫 usage —— 后者是 assistant/message 的"单次调用"用量，
        # 同名不同物会让所有按 usage 找事件的代码把两种东西混起来数。
        self.assertNotIn("usage", turn_end.payload)
        self.assertEqual(turn_end.payload["turn_usage"]["total"], 55)
        self.assertEqual(turn_end.payload["turn_usage"]["steps"], 1)

    def test_steps_counted_even_without_provider_usage(self):
        agent = Agent(llm=ScriptedLLM([text("一"), text("二")]), registry=registry())
        agent.run("第一轮")
        agent.run("第二轮")
        usage = agent.session.turn_usage(2)
        self.assertEqual(usage.steps, 1)
        self.assertEqual(usage.total(), 0)  # 没报 usage，token 为 0，但请求次数仍然知道


class TestIsolation(unittest.TestCase):
    def test_lifecycle_events_never_enter_model_view(self):
        agent = Agent(
            llm=ScriptedLLM([calls_tool("c1"), text("北京晴")]), registry=registry()
        )
        agent.run("北京天气")

        messages = agent.session.derive_messages()
        self.assertEqual([m.role for m in messages], ["user", "assistant", "tool", "assistant"])
        for message in messages:
            self.assertNotIn("turn/start", message.content or "")
            self.assertNotIn("step/end", message.content or "")

    def test_lifecycle_events_do_not_change_token_measurement(self):
        """计量节点必须全部来自消息事件；生命周期事件若混进去，压力会虚高。"""
        agent = Agent(
            llm=ScriptedLLM([calls_tool("c1"), text("北京晴")]), registry=registry()
        )
        agent.run("北京天气")

        measurement = agent.meter.measure(agent.session)
        message_seqs = {e.seq for e in agent.session.events if e.message is not None}
        self.assertTrue({node.seq for node in measurement.nodes} <= message_seqs)

    def test_payloads_are_json_serializable(self):
        """为 Phase 12 的落盘做准备：生命周期事件的 payload 不能带自定义对象。"""
        agent = Agent(
            llm=ScriptedLLM([calls_tool("c1"), text("好")]), registry=registry()
        )
        agent.run("北京天气")

        for event in agent.session.events:
            if event.kind.startswith(("turn/", "step/")):
                json.dumps(event.payload)  # 抛异常即失败


class TestReplayAndRecovery(unittest.TestCase):
    def test_next_turn_is_derived_from_log(self):
        """轮次号从日志算，不靠内存计数器 —— 恢复后不能从 1 重来。"""
        session = Session()
        session.append_turn_start(1)
        session.append_turn_end(1, TurnEnd(TurnEndKind.COMPLETED))
        self.assertEqual(session.next_turn(), 2)

        session.append_turn_start(2)
        self.assertEqual(session.next_turn(), 3)

    def test_dangling_turn_marks_crash(self):
        session = Session()
        self.assertIsNone(session.dangling_turn())

        session.append_turn_start(1)
        self.assertEqual(session.dangling_turn(), 1)

        session.append_turn_end(1, TurnEnd(TurnEndKind.COMPLETED))
        self.assertIsNone(session.dangling_turn())


class TestPureHelpers(unittest.TestCase):
    def test_sticky_merge_keeps_max_tokens(self):
        first = TurnEnd(TurnEndKind.MAX_TOKENS)
        later = TurnEnd(TurnEndKind.COMPLETED)
        self.assertIs(sticky_merge(first, later).kind, TurnEndKind.MAX_TOKENS)

    def test_sticky_merge_replaces_completed(self):
        first = TurnEnd(TurnEndKind.COMPLETED)
        later = TurnEnd(TurnEndKind.MAX_TOKENS)
        self.assertIs(sticky_merge(first, later).kind, TurnEndKind.MAX_TOKENS)

    def test_classify_finish(self):
        self.assertIs(classify_finish("length").kind, TurnEndKind.MAX_TOKENS)
        self.assertIs(classify_finish("stop").kind, TurnEndKind.COMPLETED)
        self.assertIs(classify_finish(None).kind, TurnEndKind.COMPLETED)

    def test_payload_roundtrip_omits_none(self):
        end = TurnEnd(TurnEndKind.ABORTED, reason="user")
        payload = end.to_payload()
        self.assertEqual(payload, {"kind": "aborted", "reason": "user"})
        self.assertEqual(TurnEnd.from_payload(payload), end)

    def test_accumulate_ignores_missing_usage_but_counts_steps(self):
        usage = accumulate_turn_usage([None, TokenUsage(input_tokens=7)], steps=3)
        self.assertEqual(usage.steps, 3)
        self.assertEqual(usage.total(), 7)

    def test_only_completed_is_ok(self):
        self.assertTrue(TurnEnd(TurnEndKind.COMPLETED).ok)
        for kind in (
            TurnEndKind.MAX_TOKENS,
            TurnEndKind.MAX_STEPS,
            TurnEndKind.BLOCKED,
            TurnEndKind.ABORTED,
            TurnEndKind.ERROR,
        ):
            self.assertFalse(TurnEnd(kind).ok, kind)


if __name__ == "__main__":
    unittest.main()
