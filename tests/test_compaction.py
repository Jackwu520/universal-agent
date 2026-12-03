"""Phase 7 测试：compaction（预算解析 / 区间选择 / 工具配对 / 事务 / 触发）。"""

from __future__ import annotations

import unittest

from agent import (
    Agent,
    CompactionConfig,
    CompactionConfigError,
    Compactor,
    LLMResponse,
    MockLLM,
    Session,
    ToolCall,
    ToolDefinition,
    ToolRegistry,
    ToolResultPruneConfig,
    pairing_balance,
    prune_tool_result,
    resolve_spec,
    select_compactable_range,
    simple_summarizer,
)
from agent.context.meter import TokenMeter


def make_call(call_id: str = "call_1", name: str = "get_weather") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments={"city": "北京"})


def build_long_history(s: Session, rounds: int = 12) -> None:
    """一段足够长的历史。

    为什么事务测试不能用四句话的短历史？

        摘要消息有**固定开销**：preamble + `<compacted-summary>` 标签约 40+ token。
        压一个只有 10 token 的区间，光框架就比原文贵——Harness 会直接
        判定"摘要不比被遮蔽内容小"并拒绝压缩。

        这不是缺陷，是正确行为：压缩本来只在大段历史上划算。
        所以真实的区间选择（阈值 80%、尾部只留 16%）天然选出的都是大段区间。
    """
    for i in range(rounds):
        s.append_user(f"第 {i} 轮问题：" + "请详细分析这段较长的内容" * 10)
        s.append_assistant(LLMResponse(content=f"第 {i} 轮回答：" + "这是分析结论" * 10))


def build_tool_history(s: Session) -> None:
    """一段带工具对的对话，用来验证"切点不能拆开 tool_call/result"。

    seq 0 user            balance 0
    seq 1 assistant(+call) balance 1  ← 切在这里就会拆开工具对
    seq 2 tool/result     balance 0
    seq 3 assistant       balance 0
    """
    s.append_user("北京天气怎么样？")
    s.append_assistant(LLMResponse(tool_calls=[make_call()]))
    s.append_tool_result(make_call(), "北京今天晴，24 摄氏度")
    s.append_assistant(LLMResponse(content="北京今天晴，24 摄氏度。"))


def small_config(**overrides) -> CompactionConfig:
    """小窗口配置，便于在测试里几十个 token 就触发压缩。"""
    base = dict(
        context_window=400,
        reserved_completion_tokens=40,
        headroom_tokens=40,
        threshold_ratio=0.8,
        retain_ratio=0.16,
    )
    base.update(overrides)
    return CompactionConfig(**base)  # type: ignore[arg-type]


class TestResolveSpec(unittest.TestCase):
    def test_defaults_match_harness_ratios(self):
        spec = resolve_spec(CompactionConfig(context_window=100_000, reserved_completion_tokens=0, headroom_tokens=0))
        self.assertEqual(spec.threshold_tokens, 80_000)   # 0.8 × 窗口
        self.assertEqual(spec.retain_tokens, 16_000)      # 0.16 × 消息预算

    def test_threshold_is_capped_by_pressure_budget(self):
        """小窗口上 window*ratio 可能越过 headroom，必须被 min 兜住。

        这正是 Harness 里 Math.min(contextWindow * ratio, pressureBudget) 的含义：
        光按比例算会让阈值落在"连 headroom 都吃掉"的位置。
        """
        spec = resolve_spec(
            CompactionConfig(
                context_window=1_000,
                reserved_completion_tokens=100,
                headroom_tokens=300,
                threshold_ratio=0.9,
            )
        )
        # window*0.9 = 900，pressure_budget = 1000-100-300 = 600 → 取 600
        self.assertEqual(spec.threshold_tokens, 600)

    def test_retain_must_be_less_than_threshold(self):
        with self.assertRaises(CompactionConfigError):
            resolve_spec(
                CompactionConfig(
                    context_window=1_000,
                    reserved_completion_tokens=0,
                    headroom_tokens=0,
                    threshold_ratio=0.2,
                    retain_ratio=0.5,
                )
            )

    def test_no_budget_is_rejected(self):
        with self.assertRaises(CompactionConfigError):
            resolve_spec(CompactionConfig(context_window=100, reserved_completion_tokens=100))
        with self.assertRaises(CompactionConfigError):
            resolve_spec(
                CompactionConfig(context_window=200, reserved_completion_tokens=0, headroom_tokens=200)
            )


class TestToolPairing(unittest.TestCase):
    def test_balance_marks_cut_inside_tool_pair(self):
        s = Session()
        build_tool_history(s)
        seqs = s.message_event_seqs()
        balanced = pairing_balance(s, seqs)
        # [0前, 1前, 2前, 3前, 4前] = [True, True, False, True, True]
        self.assertEqual(balanced, [True, True, False, True, True])

    def test_cut_after_assistant_with_call_is_unbalanced(self):
        """assistant 带 N 个 tool_call → 欠 N 个结果，其后的切点不平衡。"""
        s = Session()
        s.append_user("查两个城市")
        s.append_assistant(
            LLMResponse(tool_calls=[make_call("c1"), make_call("c2")])
        )
        balanced = pairing_balance(s, s.message_event_seqs())
        self.assertEqual(balanced, [True, True, False])  # 欠 2 个，仍未平衡

        s.append_tool_result(make_call("c1"), "晴")
        self.assertEqual(pairing_balance(s, s.message_event_seqs()), [True, True, False, False])
        s.append_tool_result(make_call("c2"), "雨")
        self.assertEqual(pairing_balance(s, s.message_event_seqs()), [True, True, False, False, True])


class TestSelectRange(unittest.TestCase):
    def _measure(self, s: Session):
        meter = TokenMeter()
        return meter, meter.measure(s)

    def test_returns_none_when_history_fits_in_retention(self):
        s = Session()
        build_tool_history(s)
        _, m = self._measure(s)
        # 保留预算比整段历史还大 → 没有可压缩区间
        self.assertIsNone(select_compactable_range(s, m, retain_tokens=10_000))

    def test_selected_range_keeps_recent_tail(self):
        s = Session()
        build_tool_history(s)
        _, m = self._measure(s)
        total = sum(node.tokens for node in m.nodes)

        selected = select_compactable_range(s, m, retain_tokens=total // 2)
        self.assertIsNotNone(selected)
        # 末尾节点必须留在区间之外（尾部要原样保留）
        self.assertNotEqual(selected.end, m.nodes[-1].seq)

    def test_cut_falls_back_to_balanced_boundary(self):
        """当保留起点刚好落在 tool_call 与 tool_result 之间时，必须向前回退。"""
        s = Session()
        build_tool_history(s)
        _, m = self._measure(s)
        seqs = [node.seq for node in m.nodes]
        node_tokens = [node.tokens for node in m.nodes]

        # 让累加恰好停在 seq 2（tool/result）之前 —— 那是个不平衡切点
        retain = node_tokens[3] + node_tokens[2]
        selected = select_compactable_range(s, m, retain_tokens=retain)

        self.assertIsNotNone(selected)
        # 回退到 seq 1 之前的平衡切点 → 区间只含 seq 0
        self.assertEqual(selected.start, seqs[0])
        self.assertEqual(selected.end, seqs[0])

    def test_selected_range_never_splits_tool_pair(self):
        s = Session()
        build_tool_history(s)
        _, m = self._measure(s)
        for retain in range(0, 80, 3):
            selected = select_compactable_range(s, m, retain_tokens=retain)
            if selected is None:
                continue
            balanced = pairing_balance(s, [node.seq for node in m.nodes])
            idx = [node.seq for node in m.nodes].index(selected.start)
            end_idx = [node.seq for node in m.nodes].index(selected.end)
            self.assertTrue(balanced[idx], f"retain={retain} 起点不平衡")
            self.assertTrue(balanced[end_idx + 1], f"retain={retain} 终点不平衡")


class TestCompactTransaction(unittest.TestCase):
    def _compactor(self, **overrides) -> Compactor:
        return Compactor(TokenMeter(), small_config(**overrides))

    def _prepare(self, compactor: Compactor, rounds: int = 12):
        """造一段长历史并选出可压缩区间（返回 s, selected）。"""
        s = Session()
        build_long_history(s, rounds=rounds)
        m = compactor.meter.measure(s)
        selected = select_compactable_range(s, m, retain_tokens=compactor.spec.retain_tokens)
        assert selected is not None, "长历史必须能选出压缩区间"
        return s, selected

    def test_writes_four_events_in_order(self):
        compactor = self._compactor()
        s, selected = self._prepare(compactor)

        result = compactor.compact(s, selected)
        kinds = [e.kind for e in s.events][-4:]
        self.assertEqual(kinds, ["compaction/start", "compaction/summary", "user/message", "compaction/end"])

        # 三个 seq 指向日志里真实存在的事件
        self.assertEqual(s.events[result.start_seq].kind, "compaction/start")
        self.assertEqual(s.events[result.summary_seq].kind, "compaction/summary")
        self.assertEqual(s.events[result.end_seq].kind, "compaction/end")

    def test_summary_event_does_not_carry_surface_op(self):
        """关键形状：summary 只记录，遮蔽由紧跟的 user/message 执行。

        如果 summary 事件自己也带 surface_op，就会重复遮蔽，
        而且"审计事实"和"模型视图"会混成一条事件。
        """
        compactor = self._compactor()
        s, selected = self._prepare(compactor)
        result = compactor.compact(s, selected)

        summary_event = s.events[result.summary_seq]
        self.assertIsNone(summary_event.surface_op)
        self.assertIsNone(summary_event.message)   # 不进模型视图
        self.assertIn("summary", summary_event.payload)  # type: ignore[operator]

        replace_event = s.events[result.summary_seq + 1]
        self.assertIsNotNone(replace_event.surface_op)
        self.assertEqual(replace_event.message.role, "user")  # type: ignore[union-attr]

    def test_compacted_view_starts_with_framed_summary(self):
        compactor = self._compactor()
        s, selected = self._prepare(compactor)
        compactor.compact(s, selected)

        messages = s.derive_messages()
        self.assertIn("<compacted-summary>", messages[0].content)
        self.assertIn("自动生成的历史检查点", messages[0].content)

    def test_log_only_grows(self):
        compactor = self._compactor()
        s, selected = self._prepare(compactor)
        before = len(s.events)
        compactor.compact(s, selected)
        self.assertEqual(len(s.events), before + 4)

    def test_shadow_price_recorded(self):
        """summary 事件必须记下被遮蔽内容的启发式价格（shadow price）。"""
        compactor = self._compactor()
        s, selected = self._prepare(compactor)
        result = compactor.compact(s, selected)

        self.assertGreater(result.shadowed_token_count, 0)
        self.assertEqual(len(result.shadowed_seqs), len(selected.shadowed_seqs))
        self.assertEqual(len(s.events[result.summary_seq].payload["shadowed_seqs"]), len(selected.shadowed_seqs))  # type: ignore[index]

    def test_summary_must_be_smaller_than_shadowed(self):
        """摘要不比原文小 → 压缩无收益 → 抛错，且事务必须闭合。

        这条很重要：如果不检查，会出现"压完反而更长"，
        然后触发下一轮压缩，形成压缩死循环（Harness 的
        compaction-loop-repro 测试就是防这个）。
        """
        s = Session()
        build_long_history(s, rounds=6)

        def bloated_summarizer(messages):  # 故意产出一段超长摘要
            return "很长的摘要" * 500

        compactor = Compactor(TokenMeter(), small_config(), summarize=bloated_summarizer)
        m = compactor.meter.measure(s)
        selected = select_compactable_range(s, m, retain_tokens=compactor.spec.retain_tokens)
        assert selected is not None

        with self.assertRaises(CompactionConfigError):
            compactor.compact(s, selected)

        # 失败也要写 compaction/end(error)，否则日志留下悬空的 start
        kinds = [e.kind for e in s.events]
        self.assertEqual(kinds[-1], "compaction/end")
        self.assertIn("error", s.events[-1].payload)  # type: ignore[operator]
        # 失败时不能留下 replace 遮蔽（模型视图不该被破坏）
        self.assertFalse(any(e.surface_op is not None for e in s.events))

    def test_short_history_is_refused_as_unprofitable(self):
        """短历史压不动是正确行为：固定框架成本 > 被遮蔽内容。"""
        s = Session()
        build_tool_history(s)   # 4 条短消息，约 40 token
        compactor = self._compactor()
        m = compactor.meter.measure(s)
        selected = select_compactable_range(s, m, retain_tokens=30)
        assert selected is not None

        with self.assertRaises(CompactionConfigError):
            compactor.compact(s, selected)

    def test_invalid_range_is_rejected_before_writing(self):
        """切点不合法时，必须在写任何事件之前失败（不污染日志）。"""
        s = Session()
        build_tool_history(s)
        compactor = self._compactor()
        seqs = s.message_event_seqs()
        before = len(s.events)

        from agent.compaction import SurfaceRange

        # seq 1 是 assistant(带 tool_call)，它之后的切点不平衡
        bad = SurfaceRange(start=seqs[0], end=seqs[1], shadowed_seqs=tuple(seqs[:2]))
        with self.assertRaises(ValueError):
            compactor.compact(s, bad)
        self.assertEqual(len(s.events), before)


class TestCompactIfNeeded(unittest.TestCase):
    def test_returns_none_below_threshold(self):
        s = Session()
        build_tool_history(s)
        compactor = self._compactor_with_big_window()
        self.assertIsNone(compactor.compact_if_needed(s))
        self.assertEqual(len(s.events), 4)  # 什么都没写

    def _compactor_with_big_window(self) -> Compactor:
        return Compactor(
            TokenMeter(),
            CompactionConfig(
                context_window=1_000_000,
                reserved_completion_tokens=0,
                headroom_tokens=0,
                retain_ratio=0.16,
            ),
        )

    def test_triggers_above_threshold(self):
        s = Session()
        # 造一段够长的历史
        for i in range(40):
            s.append_user(f"第 {i} 个问题：" + "内容" * 20)
            s.append_assistant(LLMResponse(content=f"第 {i} 个回答：" + "分析" * 20))

        compactor = Compactor(
            TokenMeter(),
            CompactionConfig(
                context_window=2_000,
                reserved_completion_tokens=100,
                headroom_tokens=100,
                threshold_ratio=0.8,
                retain_ratio=0.16,
            ),
        )
        spec = compactor.spec
        before = compactor.meter.measure(s)
        self.assertGreaterEqual(before.total_tokens, spec.threshold_tokens)

        result = compactor.compact_if_needed(s)
        self.assertIsNotNone(result)

        after = compactor.meter.measure(s)
        self.assertLess(after.total_tokens, before.total_tokens)
        self.assertLess(after.total_tokens, spec.threshold_tokens)

    def test_auto_false_never_compacts(self):
        s = Session()
        for i in range(40):
            s.append_user("问题" * 50)
            s.append_assistant(LLMResponse(content="回答" * 50))
        compactor = Compactor(
            TokenMeter(),
            CompactionConfig(
                context_window=2_000,
                reserved_completion_tokens=100,
                headroom_tokens=100,
                auto=False,
            ),
        )
        self.assertIsNone(compactor.compact_if_needed(s))


class TestToolResultPruner(unittest.TestCase):
    def test_short_text_is_untouched(self):
        text = "短输出"
        self.assertEqual(prune_tool_result(text), text)

    def test_long_text_keeps_head_and_tail(self):
        text = "A" * 10_000 + "B" * 10_000
        pruned = prune_tool_result(text, ToolResultPruneConfig())
        self.assertLess(len(pruned), len(text))
        self.assertTrue(pruned.startswith("A" * 4_096))
        self.assertTrue(pruned.endswith("B" * 1_024))
        self.assertIn("[... tool result middle pruned ...]", pruned)

    def test_zero_tail_is_allowed(self):
        text = "X" * 9_000
        pruned = prune_tool_result(text, ToolResultPruneConfig(head_chars=100, tail_chars=0))
        self.assertTrue(pruned.startswith("X" * 100))
        self.assertTrue(pruned.endswith("[... tool result middle pruned ...]\n\n"))


def weather_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="get_weather",
            description="查询天气",
            parameters={"city": {"type": "string"}},
            handler=lambda city: f"{city}今天晴，24 摄氏度",
        )
    )
    return registry


class TestAgentIntegration(unittest.TestCase):
    def test_agent_auto_compacts_and_view_shrinks(self):
        """端到端：小窗口 + 长对话 → Agent 自动压缩，模型视图变短。"""
        agent = Agent(
            llm=MockLLM(),
            registry=weather_registry(),
            compaction_config=CompactionConfig(
                context_window=1_200,
                reserved_completion_tokens=100,
                headroom_tokens=100,
                threshold_ratio=0.8,
                retain_ratio=0.16,
            ),
        )

        for i in range(30):
            agent.run(f"第 {i} 轮：" + "请分析这段较长的内容" * 8)

        self.assertGreater(len(agent.compaction_log), 0, "应当至少压缩过一次")

        result = agent.compaction_log[0]
        # 压缩事务的四个事件都在日志里
        kinds = {e.kind for e in agent.session.events}
        self.assertIn("compaction/start", kinds)
        self.assertIn("compaction/summary", kinds)
        self.assertIn("compaction/end", kinds)
        # 摘要进入了模型视图
        self.assertTrue(any("<compacted-summary>" in m.content for m in agent.session.derive_messages()))
        self.assertGreater(result.shadowed_token_count, 0)

    def test_compaction_opens_new_request_series(self):
        """压缩改写了视图 → 下一次请求必须开新 series（前缀缓存不能复用）。"""
        from agent import series_boundaries

        agent = Agent(
            llm=MockLLM(),
            registry=weather_registry(),
            compaction_config=CompactionConfig(
                context_window=1_200,
                reserved_completion_tokens=100,
                headroom_tokens=100,
                retain_ratio=0.16,
            ),
        )
        for i in range(30):
            agent.run(f"第 {i} 轮：" + "请分析这段较长的内容" * 8)

        reasons = [b.reason for b in series_boundaries(agent.session.events)]
        self.assertIn("series", reasons)

    def test_no_compaction_when_window_is_huge(self):
        agent = Agent(
            llm=MockLLM(),
            registry=weather_registry(),
            compaction_config=CompactionConfig(context_window=1_000_000, reserved_completion_tokens=0, headroom_tokens=0),
        )
        for i in range(20):
            agent.run(f"第 {i} 轮")
        self.assertEqual(agent.compaction_log, [])


class TestSimpleSummarizer(unittest.TestCase):
    def test_produces_smaller_text(self):
        s = Session()
        build_long_history(s, rounds=8)
        messages = s.derive_messages()
        summary = simple_summarizer(messages)
        self.assertIn("此前对话要点", summary)
        self.assertLess(len(summary), sum(len(m.content) for m in messages))

    def test_empty_input_is_safe(self):
        self.assertIn("无可摘要内容", simple_summarizer([]))


if __name__ == "__main__":
    unittest.main()
