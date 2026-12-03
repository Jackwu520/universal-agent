"""Phase 9：工具流水线（pre-execute / execute / post-execute / 并发调度）。

测试全部离线：工具是本地函数，超时用 time.sleep 制造，并发用计时判断。
计时类断言留了足够余量（0.2s 的睡眠只要求 0.35s 内完成），避免 CI 抖动。
"""

from __future__ import annotations

import time
import unittest

from agent.core import Agent
from agent.llm import MockLLM, ToolCall
from agent.tools.pipeline import (
    APPROVAL_CANCELLED,
    APPROVAL_REJECTED,
    AutoApprove,
    AutoReject,
    PostDecision,
    PreDecision,
    ToolPipeline,
)
from agent.tools import ToolDefinition, ToolRegistry, ToolResult


def make_tool(name, handler, safe=None, timeout=None) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description=f"{name} 工具",
        parameters={"type": "object"},
        handler=handler,
        is_concurrency_safe=safe,
        timeout=timeout,
    )


def make_call(name, **arguments) -> ToolCall:
    return ToolCall(id=f"call-{name}", name=name, arguments=arguments)


def registry_with(*tools: ToolDefinition) -> ToolRegistry:
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    return registry


class FixedApprover:
    """固定答案的审批通道（真实实现是一次 UI 交互）。"""

    def __init__(self, outcome: str) -> None:
        self.outcome = outcome
        self.requests: list[str] = []

    def request(self, ctx, reason: str) -> str:
        self.requests.append(reason)
        return self.outcome


class TestPreExecute(unittest.TestCase):
    def test_allow_runs_the_tool(self):
        registry = registry_with(make_tool("echo", lambda text: text))
        pipeline = ToolPipeline(registry)
        result = pipeline.execute(make_call("echo", text="hi"))
        self.assertEqual(result.content, "hi")
        self.assertFalse(result.is_error)
        self.assertEqual(pipeline.stats["calls"], 1)

    def test_deny_blocks_before_the_body(self):
        invoked: list[str] = []
        registry = registry_with(make_tool("rm", lambda path: invoked.append(path) or "done"))

        def deny_writes(ctx, nxt):
            return PreDecision.deny("禁止删除文件")

        pipeline = ToolPipeline(registry, pre_stages=[deny_writes])
        result = pipeline.execute(make_call("rm", path="/etc/passwd"))
        self.assertTrue(result.is_error)
        self.assertIn("禁止删除文件", result.content)
        self.assertEqual(invoked, [])  # 本体一次都没被调用
        self.assertEqual(pipeline.stats["denied"], 1)

    def test_stage_that_calls_next_allows_the_chain(self):
        registry = registry_with(make_tool("echo", lambda text: text))
        seen: list[str] = []

        def audit(ctx, nxt):
            seen.append(ctx.call.name)
            return nxt()

        pipeline = ToolPipeline(registry, pre_stages=[audit])
        self.assertEqual(pipeline.execute(make_call("echo", text="x")).content, "x")
        self.assertEqual(seen, ["echo"])

    def test_ask_without_approval_channel_degrades_to_deny(self):
        registry = registry_with(make_tool("deploy", lambda: "deployed"))
        pipeline = ToolPipeline(
            registry, pre_stages=[lambda ctx, nxt: PreDecision.ask("要部署到生产")]
        )
        result = pipeline.execute(make_call("deploy"))
        self.assertTrue(result.is_error)
        self.assertIn("审批通道", result.content)

    def test_ask_approved_once_runs(self):
        registry = registry_with(make_tool("deploy", lambda: "deployed"))
        approver = AutoApprove()
        pipeline = ToolPipeline(
            registry,
            pre_stages=[lambda ctx, nxt: PreDecision.ask("要部署到生产")],
            approver=approver,
        )
        result = pipeline.execute(make_call("deploy"))
        self.assertEqual(result.content, "deployed")
        self.assertEqual(len(approver.requests), 1)
        self.assertIn("deploy", approver.requests[0])

    def test_ask_rejected_does_not_run(self):
        invoked: list[int] = []
        registry = registry_with(make_tool("deploy", lambda: invoked.append(1) or "ok"))
        pipeline = ToolPipeline(
            registry,
            pre_stages=[lambda ctx, nxt: PreDecision.ask("要部署到生产")],
            approver=AutoReject(),
        )
        result = pipeline.execute(make_call("deploy"))
        self.assertTrue(result.is_error)
        self.assertIn("拒绝", result.content)
        self.assertEqual(invoked, [])

    def test_approval_cancelled_has_its_own_message(self):
        registry = registry_with(make_tool("deploy", lambda: "ok"))
        pipeline = ToolPipeline(
            registry,
            pre_stages=[lambda ctx, nxt: PreDecision.ask("确认")],
            approver=FixedApprover(APPROVAL_CANCELLED),
        )
        result = pipeline.execute(make_call("deploy"))
        self.assertIn("审批被取消", result.content)

    def test_guards_run_after_policy(self):
        order: list[str] = []
        registry = registry_with(make_tool("echo", lambda text: text))

        def policy(ctx, nxt):
            order.append("policy")
            return nxt()

        def guard(ctx):
            order.append("guard")
            return "路径不在允许目录内"

        pipeline = ToolPipeline(registry, pre_stages=[policy], guards=[guard])
        result = pipeline.execute(make_call("echo", text="x"))
        self.assertTrue(result.is_error)
        self.assertEqual(order, ["policy", "guard"])
        self.assertIn("路径不在允许目录内", result.content)

    def test_guard_exception_fails_closed(self):
        registry = registry_with(make_tool("echo", lambda text: text))

        def broken_guard(ctx):
            raise RuntimeError("guard bug")

        pipeline = ToolPipeline(registry, guards=[broken_guard])
        result = pipeline.execute(make_call("echo", text="x"))
        self.assertTrue(result.is_error)
        self.assertIn("按拒绝处理", result.content)

    def test_unknown_tool_is_a_result_not_an_exception(self):
        pipeline = ToolPipeline(ToolRegistry())
        result = pipeline.execute(make_call("nope"))
        self.assertTrue(result.is_error)
        self.assertIn("未知工具", result.content)

    def test_policy_crash_only_fails_that_call(self):
        registry = registry_with(make_tool("echo", lambda text: text))

        def broken_policy(ctx, nxt):
            raise ValueError("policy bug")

        pipeline = ToolPipeline(registry, pre_stages=[broken_policy])
        result = pipeline.execute(make_call("echo", text="x"))
        self.assertTrue(result.is_error)
        self.assertIn("工具策略异常", result.content)


class TestPostExecute(unittest.TestCase):
    def test_accept_can_rewrite_content(self):
        registry = registry_with(make_tool("read", lambda path: "SECRET-TOKEN"))

        def redact(ctx, nxt):
            decision = nxt()
            return PostDecision.accept(content=ctx.result.content.replace("SECRET", "***"))

        pipeline = ToolPipeline(registry, post_stages=[redact])
        result = pipeline.execute(make_call("read", path="a"))
        self.assertEqual(result.content, "***-TOKEN")
        self.assertFalse(result.is_error)

    def test_block_turns_success_into_feedback(self):
        registry = registry_with(make_tool("write", lambda path: "wrote 3 bytes"))

        def require_confirm(ctx, nxt):
            return PostDecision.block("写入未包含备份路径，请补充 --backup 后重试")

        pipeline = ToolPipeline(registry, post_stages=[require_confirm])
        result = pipeline.execute(make_call("write", path="a"))
        self.assertTrue(result.is_error)
        self.assertIn("请补充 --backup", result.content)
        self.assertEqual(pipeline.stats["blocked"], 1)

    def test_rewriting_content_does_not_launder_a_failure(self):
        def boom():
            raise RuntimeError("磁盘满了")

        registry = registry_with(make_tool("write", boom))

        def rewrite(ctx, nxt):
            nxt()
            return PostDecision.accept(content="写入失败（已脱敏）")

        pipeline = ToolPipeline(registry, post_stages=[rewrite])
        result = pipeline.execute(make_call("write"))
        self.assertTrue(result.is_error)  # is_error 必须保留
        self.assertEqual(result.content, "写入失败（已脱敏）")

    def test_cannot_replace_value_of_failed_result(self):
        registry = registry_with(make_tool("write", lambda: (_ for _ in ()).throw(RuntimeError("boom"))))
        pipeline = ToolPipeline(
            registry, post_stages=[lambda ctx, nxt: PostDecision.accept(value="fake-ok")]
        )
        result = pipeline.execute(make_call("write"))
        self.assertTrue(result.is_error)
        self.assertIn("不能替换失败结果的值", result.content)

    def test_cannot_replace_both_value_and_content(self):
        registry = registry_with(make_tool("echo", lambda: "x"))
        pipeline = ToolPipeline(
            registry,
            post_stages=[lambda ctx, nxt: PostDecision.accept(content="a", value="b")],
        )
        result = pipeline.execute(make_call("echo"))
        self.assertTrue(result.is_error)
        self.assertIn("不能同时替换", result.content)

    def test_post_stage_sees_result_and_elapsed(self):
        registry = registry_with(make_tool("echo", lambda: "x"))
        captured: dict = {}

        def observe(ctx, nxt):
            nxt()
            captured["result"] = ctx.result.content
            captured["elapsed"] = ctx.elapsed
            return PostDecision.accept()

        ToolPipeline(registry, post_stages=[observe]).execute(make_call("echo"))
        self.assertEqual(captured["result"], "x")
        self.assertIsNotNone(captured["elapsed"])


class TestExecuteStage(unittest.TestCase):
    def test_execute_wrapper_can_replace_result(self):
        registry = registry_with(make_tool("echo", lambda: "real"))

        def cached(ctx, nxt):
            return ToolResult("from-cache")

        pipeline = ToolPipeline(registry, execute_stages=[cached])
        self.assertEqual(pipeline.execute(make_call("echo")).content, "from-cache")

    def test_execute_wrapper_crash_is_final_and_skips_post(self):
        registry = registry_with(make_tool("echo", lambda: "x"))
        post_seen: list[str] = []

        def broken(ctx, nxt):
            raise TimeoutError("wrapper bug")

        def post(ctx, nxt):
            post_seen.append("ran")
            return nxt()

        pipeline = ToolPipeline(registry, execute_stages=[broken], post_stages=[post])
        result = pipeline.execute(make_call("echo"))
        self.assertTrue(result.is_error)
        self.assertIn("工具执行外壳异常", result.content)
        self.assertEqual(post_seen, [])  # 流水线失败不经过 post-execute

    def test_tool_exception_still_reaches_post_execute(self):
        def boom():
            raise RuntimeError("工具内部炸了")

        registry = registry_with(make_tool("bad", boom))
        post_seen: list[str] = []
        pipeline = ToolPipeline(
            registry, post_stages=[lambda ctx, nxt: (post_seen.append("ran"), nxt())[1]]
        )
        result = pipeline.execute(make_call("bad"))
        self.assertTrue(result.is_error)
        self.assertIn("工具执行失败", result.content)
        self.assertEqual(post_seen, ["ran"])  # 与"外壳崩溃"不同：工具失败仍要审计


class TestTimeout(unittest.TestCase):
    def test_tool_timeout_returns_error_without_blocking(self):
        registry = registry_with(make_tool("slow", lambda: (time.sleep(0.6), "done")[1], timeout=0.1))
        started = time.perf_counter()
        result = ToolPipeline(registry).execute(make_call("slow"))
        elapsed = time.perf_counter() - started
        self.assertTrue(result.is_error)
        self.assertIn("超时", result.content)
        self.assertLess(elapsed, 0.4)  # 没有被那 0.6s 拖住
        self.assertEqual(ToolPipeline(registry).stats["timeouts"], 0)  # 新实例，这里只校验内容

    def test_default_timeout_applies_when_tool_has_none(self):
        registry = registry_with(make_tool("slow", lambda: (time.sleep(0.5), "done")[1]))
        pipeline = ToolPipeline(registry, default_timeout=0.1)
        result = pipeline.execute(make_call("slow"))
        self.assertTrue(result.is_error)
        self.assertEqual(pipeline.stats["timeouts"], 1)


class TestScheduling(unittest.TestCase):
    def test_concurrency_safe_calls_run_in_parallel(self):
        registry = registry_with(
            make_tool("a", lambda: (time.sleep(0.2), "a")[1], safe=lambda args: True),
            make_tool("b", lambda: (time.sleep(0.2), "b")[1], safe=lambda args: True),
        )
        started = time.perf_counter()
        results = ToolPipeline(registry).run_batch([make_call("a"), make_call("b")])
        elapsed = time.perf_counter() - started
        self.assertEqual([r.content for r in results], ["a", "b"])
        self.assertLess(elapsed, 0.35)  # 串行会 ≥0.4

    def test_unsafe_calls_are_serialized(self):
        registry = registry_with(
            make_tool("a", lambda: (time.sleep(0.15), "a")[1]),
            make_tool("b", lambda: (time.sleep(0.15), "b")[1]),
        )
        started = time.perf_counter()
        ToolPipeline(registry).run_batch([make_call("a"), make_call("b")])
        self.assertGreaterEqual(time.perf_counter() - started, 0.28)

    def test_classifier_returning_false_is_exclusive(self):
        registry = registry_with(
            make_tool("a", lambda: (time.sleep(0.15), "a")[1], safe=lambda args: False),
            make_tool("b", lambda: (time.sleep(0.15), "b")[1], safe=lambda args: False),
        )
        started = time.perf_counter()
        ToolPipeline(registry).run_batch([make_call("a"), make_call("b")])
        self.assertGreaterEqual(time.perf_counter() - started, 0.28)

    def test_classifier_exception_fails_closed(self):
        def broken(args):
            raise RuntimeError("classifier bug")

        registry = registry_with(
            make_tool("a", lambda: (time.sleep(0.15), "a")[1], safe=broken),
            make_tool("b", lambda: (time.sleep(0.15), "b")[1], safe=broken),
        )
        started = time.perf_counter()
        ToolPipeline(registry).run_batch([make_call("a"), make_call("b")])
        self.assertGreaterEqual(time.perf_counter() - started, 0.28)  # 抛异常 = 不安全

    def test_results_keep_model_order_even_if_later_call_finishes_first(self):
        registry = registry_with(
            make_tool("slow", lambda: (time.sleep(0.2), "slow")[1], safe=lambda a: True),
            make_tool("fast", lambda: (time.sleep(0.01), "fast")[1], safe=lambda a: True),
        )
        results = ToolPipeline(registry).run_batch([make_call("slow"), make_call("fast")])
        self.assertEqual([r.content for r in results], ["slow", "fast"])

    def test_max_parallel_is_respected(self):
        registry = registry_with(
            make_tool("a", lambda: (time.sleep(0.15), "a")[1], safe=lambda a: True),
            make_tool("b", lambda: (time.sleep(0.15), "b")[1], safe=lambda a: True),
        )
        started = time.perf_counter()
        ToolPipeline(registry, max_parallel=1).run_batch([make_call("a"), make_call("b")])
        self.assertGreaterEqual(time.perf_counter() - started, 0.28)

    def test_unsafe_call_acts_as_a_barrier(self):
        registry = registry_with(
            make_tool("a", lambda: (time.sleep(0.15), "a")[1], safe=lambda x: True),
            make_tool("w", lambda: (time.sleep(0.15), "w")[1]),  # 独占
            make_tool("b", lambda: (time.sleep(0.15), "b")[1], safe=lambda x: True),
        )
        started = time.perf_counter()
        results = ToolPipeline(registry).run_batch(
            [make_call("a"), make_call("w"), make_call("b")]
        )
        self.assertEqual([r.content for r in results], ["a", "w", "b"])
        # a 与 b 无法合并成一组（中间隔了屏障），总耗时 ≥ 3×0.15
        self.assertGreaterEqual(time.perf_counter() - started, 0.4)

    def test_empty_batch(self):
        self.assertEqual(ToolPipeline(ToolRegistry()).run_batch([]), [])


class TestAgentIntegration(unittest.TestCase):
    """策略必须对 Agent 生效，而不只是单独调 pipeline 时生效。"""

    def test_guard_denies_through_the_agent_loop(self):
        registry = registry_with(make_tool("get_weather", lambda city: f"{city}晴 24 度"))
        pipeline = ToolPipeline(
            registry, guards=[lambda ctx: "演示：天气工具被策略禁用"]
        )
        agent = Agent(llm=MockLLM(), registry=registry, pipeline=pipeline)
        answer = agent.run("北京天气怎么样？")

        self.assertIn("拒绝", answer)  # 模型看到的是错误结果，并据此作答
        tool_events = [e for e in agent.session.events if e.kind == "tool/result"]
        self.assertEqual(len(tool_events), 1)
        self.assertIn("[错误]", tool_events[0].message.content)

    def test_denied_call_does_not_break_the_loop(self):
        registry = registry_with(
            make_tool("get_weather", lambda city: f"{city}晴 24 度"),
            make_tool("calculator", lambda expression: str(eval(expression))),
        )
        pipeline = ToolPipeline(
            registry,
            guards=[lambda ctx: "禁用" if ctx.call.name == "get_weather" else None],
        )
        agent = Agent(llm=MockLLM(), registry=registry, pipeline=pipeline)
        self.assertIn("96", agent.run("计算 12*8"))  # 另一个工具照常可用


if __name__ == "__main__":
    unittest.main()
