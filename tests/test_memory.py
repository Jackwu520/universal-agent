"""Phase 10 测试：Memory（解析 / 作用域 / 预算 / 变更检测 / 压缩保护）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent import (
    Agent,
    CompactionConfig,
    LLMResponse,
    MemoryManager,
    MemorySource,
    MemoryTier,
    Message,
    MockLLM,
    Session,
    ToolRegistry,
    load_document,
    parse_markdown,
    render_memory,
    resolve_scopes,
    select_compactable_range,
)
from agent.context.meter import TokenMeter


def src(name: str, tier: MemoryTier = MemoryTier.FACT, scope: str = "workspace:default") -> MemorySource:
    return MemorySource(path=name, scope=scope, tier=tier)


class RecordingMock(MockLLM):
    """记录每次请求的 messages，用来断言"模型实际看到了什么"。"""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[list[Message]] = []

    def chat(self, messages, tools, request_key=None):  # type: ignore[override]
        self.requests.append(list(messages))
        return super().chat(messages, tools, request_key=request_key)


class TestParse(unittest.TestCase):
    def test_sections_and_key_value(self):
        records = parse_markdown(
            "## 用户偏好\n- 称呼: 老板\n- 语言: 简体中文\n", src("MEMORY.md")
        )
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0].key, "用户偏好/称呼")
        self.assertEqual(records[0].value, "老板")
        self.assertEqual(records[0].section, "用户偏好")

    def test_plain_text_line_becomes_key_equal_value(self):
        """纯文本条目（WorkBuddy 的日日志就是这种）也要能进来。"""
        records = parse_markdown("## 约定\n- 提交前必须测试全绿\n", src("AGENTS.md"))
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].key, "约定/提交前必须测试全绿")
        self.assertEqual(records[0].value, "提交前必须测试全绿")

    def test_chinese_colon_is_separator(self):
        records = parse_markdown("## s\n- 称呼：老板\n", src("M.md"))
        self.assertEqual(records[0].key, "s/称呼")
        self.assertEqual(records[0].value, "老板")

    def test_metadata_overrides_tier_scope_expires(self):
        records = parse_markdown(
            "## s\n- 临时: 开会别推送  <!-- tier:T3 scope:device:phone expires:2026-12-05 -->\n",
            src("M.md"),
        )
        record = records[0]
        self.assertIs(record.tier, MemoryTier.EVENT)
        self.assertEqual(record.scope, "device:phone")
        self.assertEqual(record.expires_at, "2026-12-05")

    def test_invalid_tier_falls_back_to_default(self):
        """写错档位不该炸掉整个文件——一条注释写错就丢全部记忆是不可接受的。"""
        records = parse_markdown("## s\n- a: b  <!-- tier:T9 -->\n", src("M.md", MemoryTier.RULE))
        self.assertIs(records[0].tier, MemoryTier.RULE)

    def test_ignores_non_item_lines(self):
        text = "# 标题\n\n这是一段说明文字。\n\n```\n- 代码块里的不算\n```\n\n## s\n- 真条目: 是\n"
        records = parse_markdown(text, src("M.md"))
        self.assertEqual([r.value for r in records], ["是"])

    def test_missing_file_is_not_an_error(self):
        doc = load_document(src("/definitely/not/here.md"))
        self.assertEqual(doc.records, [])
        self.assertIsNone(doc.error)
        self.assertEqual(doc.digest, "")


class TestScopeResolution(unittest.TestCase):
    def _rec(self, scope: str, key: str, value: str, tier=MemoryTier.FACT):
        return parse_markdown(f"## s\n- {key}: {value}\n", src("M.md", tier, scope))[0]

    def test_more_specific_scope_wins(self):
        records = [
            self._rec("user:me", "s/城市", "北京"),
            self._rec("device:phone", "s/城市", "上海"),
        ]
        merged = resolve_scopes(records, ["user:me", "device:phone"])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].value, "上海")

    def test_scope_not_in_chain_is_excluded(self):
        records = [self._rec("device:kitchen", "s/温度", "24")]
        self.assertEqual(resolve_scopes(records, ["user:me"]), [])

    def test_tier_order_puts_rules_first(self):
        records = [
            self._rec("workspace:default", "s/事实", "x", MemoryTier.FACT),
            self._rec("workspace:default", "s/规则", "y", MemoryTier.RULE),
        ]
        merged = resolve_scopes(records, ["workspace:default"])
        self.assertIs(merged[0].tier, MemoryTier.RULE)

    def test_same_tier_keeps_file_order(self):
        """同档位内保持文件出现顺序——人写的顺序就是模型读到的顺序。"""
        text = "## s\n- 第一: 1\n- 第二: 2\n- 第三: 3\n"
        records = parse_markdown(text, src("M.md"))
        merged = resolve_scopes(records, ["workspace:default"])
        self.assertEqual([r.value for r in merged], ["1", "2", "3"])


class TestRender(unittest.TestCase):
    def test_render_is_byte_stable(self):
        """同样的记录必须渲染出完全相同的字节，否则指纹每轮抖动。"""
        records = parse_markdown("## s\n- a: 1\n- b: 2\n", src("M.md"))
        first = render_memory(records).text
        for _ in range(5):
            self.assertEqual(render_memory(records).text, first)

    def test_plain_text_renders_once(self):
        records = parse_markdown("## s\n- 测试必须全绿\n", src("M.md"))
        text = render_memory(records).text
        self.assertIn("- 测试必须全绿", text)
        self.assertNotIn("测试必须全绿: 测试必须全绿", text)

    def test_budget_drops_whole_items_from_tail(self):
        """超预算按整条丢，且先丢最低优先级（T3 在尾部）。"""
        lines = [f"- 事实{i}: 短值" for i in range(5)]
        lines.append("- 临时: " + "很长的临时内容" * 20 + "  <!-- tier:T3 -->")
        records = parse_markdown("## s\n" + "\n".join(lines), src("M.md"))

        full = render_memory(records)
        self.assertEqual(full.omitted, 0)

        # 预算只砍掉约一条的空间：截断应停在 T3 之前
        tight = render_memory(records, max_bytes=len(full.text.encode()) - 120)
        self.assertEqual(tight.omitted_keys, ["s/临时"])
        self.assertEqual(len(tight.records), 5)

    def test_truncation_is_a_single_cut_not_a_filter(self):
        """一旦放不下就整体截断，不允许"跳过长的、塞下后面的短的"。

        挑着塞会产生跳号的碎片，模型读到"第 1、2、4 条"会比只读到
        "第 1、2 条"更容易误解成信息缺失的原因不明。
        """
        lines = [f"- 条{i}: {'值' * (5 if i == 2 else 1)}" for i in range(5)]
        records = parse_markdown("## s\n" + "\n".join(lines), src("M.md"))
        full = render_memory(records)

        # 预算刚好放不下第 3 条，但后面两条很短、单看是放得下的
        tight = render_memory(records, max_bytes=len(full.text.encode()) - 200)
        kept_keys = [r.key for r in tight.records]
        # 被丢的必须全部是尾部（不能中间丢、后面留）
        self.assertEqual(kept_keys + tight.omitted_keys, [f"s/条{i}" for i in range(5)])

    def test_budget_too_small_degrades_to_notice(self):
        records = parse_markdown("## s\n- a: b\n", src("M.md"))
        tiny = render_memory(records, max_bytes=60)
        self.assertIn("记忆超出预算", tiny.text)
        self.assertEqual(tiny.records, [])

    def test_digest_ignores_wording(self):
        """指纹只由内容决定：加不加"这是替换"的措辞，指纹必须相同。

        如果指纹把措辞算进去，会形成死循环：基线写 D1 → 下一轮渲染出
        带措辞的 D1' → 判定"变了" → 又写一条 update → 永远收敛不了。
        """
        records = parse_markdown("## s\n- a: 1\n", src("M.md"))
        plain = render_memory(records)
        replaced = render_memory(records, replace=True)

        self.assertNotEqual(plain.text, replaced.text)   # 措辞不同
        self.assertEqual(plain.digest, replaced.digest)  # 指纹相同


class TestSync(unittest.TestCase):
    def _manager(self, tmp: Path) -> MemoryManager:
        (tmp / "AGENTS.md").write_text("## 提交\n- 测试必须全绿\n", encoding="utf-8")
        (tmp / "MEMORY.md").write_text("## 用户偏好\n- 称呼: 老板\n", encoding="utf-8")
        return MemoryManager.from_workspace(tmp)

    def test_first_sync_writes_protected_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = self._manager(Path(tmp))
            session = Session()
            event = manager.sync(session)

            self.assertIsNotNone(event)
            self.assertEqual(event.kind, "memory/baseline")
            self.assertTrue(event.protected)
            self.assertIn("测试必须全绿", event.message.content)
            self.assertIn("称呼: 老板", event.message.content)

    def test_second_sync_is_a_noop(self):
        """内容没变就一个字节都不写——日志噪音会让"请求为什么变了"无从判断。"""
        with tempfile.TemporaryDirectory() as tmp:
            manager = self._manager(Path(tmp))
            session = Session()
            manager.sync(session)
            before = len(session)

            self.assertIsNone(manager.sync(session))
            self.assertEqual(len(session), before)

    def test_change_appends_full_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = self._manager(Path(tmp))
            session = Session()
            first = manager.sync(session)

            (Path(tmp) / "MEMORY.md").write_text("## 用户偏好\n- 称呼: 老板娘\n", encoding="utf-8")
            second = manager.sync(session)

            self.assertIsNotNone(second)
            self.assertEqual(second.kind, "memory/update")
            self.assertTrue(second.protected)
            self.assertIn("完整替换", second.message.content)
            self.assertEqual(second.payload["previous_digest"], first.payload["digest"])
            # 旧基线仍在日志里（append-only），只是被声明为失效
            self.assertEqual(session.events[0].kind, "memory/baseline")

    def test_empty_memory_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = MemoryManager.from_workspace(Path(tmp))
            session = Session()
            self.assertIsNone(manager.sync(session))
            self.assertEqual(len(session), 0)

    def test_digest_is_read_back_from_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = self._manager(Path(tmp))
            session = Session()
            event = manager.sync(session)
            self.assertEqual(session.memory_digest(), event.payload["digest"])

    def test_update_supersedes_old_baseline_in_view(self):
        """日志里两份基线都在，但模型只该看到最新那份。

        两份同时进上下文有两个坏处：白花 token；模型可能把
        "称呼：老板"和"称呼：老板娘"叠起来理解。
        """
        with tempfile.TemporaryDirectory() as tmp:
            manager = self._manager(Path(tmp))
            session = Session()
            manager.sync(session)
            (Path(tmp) / "MEMORY.md").write_text("## 用户偏好\n- 称呼: 老板娘\n", encoding="utf-8")
            manager.sync(session)

            visible = [m.content for m in session.derive_messages() if "工作区记忆" in m.content]
            self.assertEqual(len(visible), 1)
            self.assertIn("老板娘", visible[0])
            self.assertNotIn("称呼: 老板\n", visible[0])
            # 日志本身没有删任何东西（append-only）
            self.assertEqual(len([e for e in session.events if e.kind.startswith("memory/")]), 2)

    def test_update_bumps_surface_generation(self):
        """视图被改写就必须重置 series，否则 provider 会以为前缀还能复用。"""
        with tempfile.TemporaryDirectory() as tmp:
            manager = self._manager(Path(tmp))
            session = Session()
            manager.sync(session)
            self.assertEqual(session.surface_generation, 0)

            (Path(tmp) / "MEMORY.md").write_text("## 用户偏好\n- 称呼: 老板娘\n", encoding="utf-8")
            manager.sync(session)
            self.assertEqual(session.surface_generation, 1)

    def test_baseline_is_the_first_visible_message(self):
        """记忆基线必须排在历史最前面——"记忆先于本轮对话"要体现在顺序里。"""
        with tempfile.TemporaryDirectory() as tmp:
            manager = self._manager(Path(tmp))
            session = Session()
            manager.sync(session)
            session.append_user("你好")

            messages = session.derive_messages()
            self.assertIn("工作区记忆", messages[0].content)
            self.assertEqual(messages[1].content, "你好")


class TestCompactionProtection(unittest.TestCase):
    """记忆基线在日志最前面，压缩正是从最老的开始选——必须被保护。"""

    def _long_history(self, session: Session, prefix: str, rounds: int = 10) -> None:
        for i in range(rounds):
            session.append_user(f"{prefix}{i}：" + "请详细分析这段内容" * 12)
            session.append_assistant(LLMResponse(content=f"回答{i}：" + "结论" * 12))

    def _measure(self, session: Session):
        meter = TokenMeter()
        session.request_header()  # 触发折叠，避免 header 未初始化
        return meter.measure(session)

    def test_baseline_is_never_shadowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "MEMORY.md").write_text("## 用户\n- 称呼: 老板\n", encoding="utf-8")
            manager = MemoryManager.from_workspace(Path(tmp))

            session = Session()
            baseline = manager.sync(session)
            self._long_history(session, "背景")

            measurement = self._measure(session)
            total = sum(node.tokens for node in measurement.nodes)
            selected = select_compactable_range(session, measurement, retain_tokens=max(1, total // 3))

            self.assertIsNotNone(selected)
            self.assertGreater(selected.start, baseline.seq, "区间不应从基线开始")

    def test_update_in_the_middle_caps_the_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = MemoryManager.from_workspace(Path(tmp))
            (Path(tmp) / "MEMORY.md").write_text("## 用户\n- 称呼: 老板\n", encoding="utf-8")
            manager.load()

            session = Session()
            manager.sync(session)
            self._long_history(session, "早期", rounds=6)

            # 中途改记忆 → 一条 protected 事件落在历史中间
            (Path(tmp) / "MEMORY.md").write_text("## 用户\n- 称呼: 老板娘\n", encoding="utf-8")
            manager.load()
            update = manager.sync(session)
            self.assertEqual(update.kind, "memory/update")

            self._long_history(session, "后期", rounds=6)

            measurement = self._measure(session)
            selected = select_compactable_range(session, measurement, retain_tokens=1)
            self.assertIsNotNone(selected)
            # 区间必须停在 update 之前，不能跨过它
            self.assertLess(selected.end, update.seq)


class TestAgentIntegration(unittest.TestCase):
    def test_memory_is_visible_to_the_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "MEMORY.md").write_text("## 用户\n- 称呼: 老板\n", encoding="utf-8")
            manager = MemoryManager.from_workspace(Path(tmp))

            llm = RecordingMock()
            agent = Agent(llm=llm, registry=ToolRegistry(), memory=manager)
            agent.run("你好")

            first_request = llm.requests[0]
            # messages[0] 是 system；记忆基线是 messages[1]（本轮用户输入之前）
            self.assertIn("称呼: 老板", first_request[1].content)

    def test_second_turn_does_not_duplicate_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "MEMORY.md").write_text("## 用户\n- 称呼: 老板\n", encoding="utf-8")
            manager = MemoryManager.from_workspace(Path(tmp))

            agent = Agent(llm=RecordingMock(), registry=ToolRegistry(), memory=manager)
            agent.run("第一轮")
            agent.run("第二轮")

            kinds = [event.kind for event in agent.session.events]
            self.assertEqual(kinds.count("memory/baseline"), 1)
            self.assertEqual(kinds.count("memory/update"), 0)

    def test_agent_without_memory_behaves_as_before(self):
        agent = Agent(llm=RecordingMock(), registry=ToolRegistry())
        agent.run("你好")
        # 断言"第一条**消息**"而不是"第一条事件"：Phase 11 之后日志以 turn/start 开头，
        # 那条事件不带 message，本来就不属于对话内容。用消息序列断言更准确也更稳。
        message_kinds = [e.kind for e in agent.session.events if e.message is not None]
        self.assertEqual(message_kinds[0], "user/message")


if __name__ == "__main__":
    unittest.main()
