"""Phase 12 测试：会话持久化（JSONL）+ 崩溃恢复。

分四组：
    Codec          编解码往返 / 未知事件 fail-closed
    Store          惰性物化 / torn tail / 断号 / 版本 / 锁 / 回滚
    Repair         悬空轮次补全 / started 与 not_started 区分
    Integration    恢复后投影一致 / 轮次号不重 / Agent 续聊记 resume
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent.session.codec import CodecError, UnsupportedEventError, dumps_event, loads_event
from agent.core import Agent
from agent.llm import LLMResponse, MockLLM, TokenUsage, ToolCall
from agent.session.persistence import (
    SessionCorruptionError,
    SessionExistsError,
    SessionLockedError,
    SessionNotFoundError,
    SessionStore,
    SessionUnsupportedError,
)
from agent.request import CallConfig, RequestContext, RequestHeader
from agent.turn import TurnEnd, TurnEndKind


class _TempStoreCase(unittest.TestCase):
    """每个测试一个独立根目录；所有打开的会话在 tearDown 时关闭。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ua-sess-"))
        self.store = SessionStore(self.tmp)
        self._opened = []

    def tearDown(self) -> None:
        for session in self._opened:
            try:
                session.close()
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def create(self, sid: str):
        session = self.store.create(sid)
        self._opened.append(session)
        return session

    def open(self, sid: str, repair: bool = True):
        session = self.store.open(sid, repair=repair)
        self._opened.append(session)
        return session

    def path(self, sid: str) -> Path:
        return self.store.log_path(sid)

    def lines(self, sid: str) -> list[dict]:
        text = self.path(sid).read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]


class TestCodec(unittest.TestCase):
    """编解码必须严格对称：写出去什么样，读回来就什么样。"""

    def _roundtrip(self, event):
        return loads_event(dumps_event(event))

    def test_user_message_roundtrip(self) -> None:
        from agent.session import Session

        s = Session()
        ev = s.append_user("你好，世界")
        self.assertEqual(self._roundtrip(ev), ev)

    def test_assistant_with_usage_roundtrip(self) -> None:
        from agent.session import Session

        s = Session()
        ev = s.append_assistant(
            LLMResponse(
                content="答",
                tool_calls=[ToolCall(id="c1", name="calc", arguments={"x": 1})],
                usage=TokenUsage(input_tokens=10, output_tokens=3, cache_read_tokens=64),
                finish_reason="stop",
            )
        )
        back = self._roundtrip(ev)
        self.assertEqual(back, ev)
        # usage 必须是 TokenUsage 对象，不能变成 dict——token_meter 要调 .total()
        self.assertIsInstance(back.payload["usage"], TokenUsage)
        self.assertEqual(back.payload["usage"].total(), 77)

    def test_header_roundtrip_preserves_types(self) -> None:
        from agent.session import Session

        s = Session()
        header = RequestHeader(
            config=CallConfig(provider="p", model="m", temperature=0.2),
            tools=({"name": "a", "parameters": {"type": "object"}},),
        )
        ev = s.append_request_header(header, reason="initial", starts_series=True)
        back = self._roundtrip(ev)
        self.assertEqual(back.payload["header"], header)
        # tools 必须是 tuple：header_equals 逐项比较、canonical 语义依赖它是定长序列
        self.assertIsInstance(back.payload["header"].tools, tuple)
        self.assertIsInstance(back.payload["header"].config, CallConfig)

    def test_context_roundtrip(self) -> None:
        from agent.session import Session

        s = Session()
        ctx = RequestContext(provider="p", model="m", context_window=128000, system_prompt_hash="abc")
        ev = s.append_request_context(ctx)
        back = self._roundtrip(ev)
        self.assertEqual(back.payload["context"], ctx)

    def test_compaction_summary_keeps_tuple_range(self) -> None:
        from agent.session import Session

        s = Session()
        s.append_compaction_start("c1")
        ev = s.append_compaction_summary("c1", "摘要", (0, 5), [0, 1, 2, 3, 4, 5], 100)
        back = self._roundtrip(ev)
        # tuple 变 list 是最典型的"写读不对称"：投影时拿 list 当区间会算出别的东西
        self.assertIsInstance(back.payload["shadowed_range"], tuple)
        self.assertEqual(back.payload["shadowed_range"], (0, 5))
        self.assertEqual(back, ev)

    def test_turn_end_roundtrip(self) -> None:
        from agent.session import Session

        s = Session()
        ev = s.append_turn_end(
            3, TurnEnd(TurnEndKind.MAX_TOKENS, detail="被切断"), None
        )
        back = self._roundtrip(ev)
        self.assertEqual(back, ev)
        end = TurnEnd.from_payload(back.payload["reason"])
        self.assertIs(end.kind, TurnEndKind.MAX_TOKENS)

    def test_memory_event_roundtrip(self) -> None:
        from agent.session import Session

        s = Session()
        ev = s.append_memory_baseline("记忆", "d1", record_count=2, omitted=1, omitted_keys=["k"])
        self.assertEqual(self._roundtrip(ev), ev)

    def test_surface_op_roundtrip(self) -> None:
        from agent.session import Session

        s = Session()
        ev = s.append_compaction_replace("摘要", 0, 4, [1, 2])
        back = self._roundtrip(ev)
        self.assertEqual(back.surface_op.start_seq, 0)
        self.assertEqual(back.surface_op.end_seq, 4)
        self.assertEqual(back, ev)

    def test_empty_tool_calls_not_serialized(self) -> None:
        from agent.session import Session

        s = Session()
        line = dumps_event(s.append_user("x"))
        self.assertNotIn("tool_calls", line)
        # 空字段写出来是噪音，还会让人误以为"这次真的没有工具调用"是个显式声明
        self.assertNotIn("payload", line)

    def test_protected_flag_roundtrip(self) -> None:
        from agent.session import Session

        s = Session()
        ev = s.append_memory_baseline("m", "d")
        back = self._roundtrip(ev)
        self.assertTrue(back.protected)
        self.assertEqual(back.supersedes, "memory")

    def test_unknown_event_refused(self) -> None:
        line = '{"seq":0,"kind":"future/thing","payload":{"x":1}}'
        with self.assertRaises(UnsupportedEventError):
            loads_event(line)

    def test_unknown_ignorable_event_preserved_verbatim(self) -> None:
        line = '{"seq":0,"kind":"future/thing","ignorable":true,"payload":{"x":1}}'
        ev = loads_event(line)
        self.assertEqual(ev.kind, "future/thing")
        # 保留原件，写回时字节不变：既不错号，也不丢掉未来版本的信息
        self.assertEqual(json.loads(dumps_event(ev)), json.loads(line))

    def test_bad_json_raises_codec_error(self) -> None:
        with self.assertRaises(CodecError):
            loads_event("{not json")


class TestStore(_TempStoreCase):
    def test_create_is_lazy(self) -> None:
        self.create("lazy")
        # dsh 原话：created-but-never-appended leaves nothing on disk
        self.assertFalse(self.path("lazy").exists())

    def test_first_append_materializes_header(self) -> None:
        s = self.create("mat")
        s.append_user("hi")
        lines = self.lines("mat")
        self.assertEqual(lines[0]["kind"], "session/header")
        self.assertEqual(lines[0]["format_version"], 1)
        self.assertEqual(lines[1]["kind"], "user/message")

    def test_roundtrip_through_file(self) -> None:
        s = self.create("rt")
        s.append_turn_start(1)
        s.append_user("问题")
        s.append_assistant(LLMResponse(content="答案"))
        s.append_turn_end(1, TurnEnd(TurnEndKind.COMPLETED))
        before = s.events
        s.close()

        s2 = self.open("rt")
        self.assertEqual(len(s2), len(before))
        for original, restored in zip(before, s2.events):
            self.assertEqual(original, restored)

    def test_torn_tail_discarded_and_truncated(self) -> None:
        s = self.create("torn")
        s.append_user("a")
        s.append_user("b")
        s.close()

        with open(self.path("torn"), "ab") as fh:
            fh.write(b'{"seq":2,"kind":"user/mess')  # 崩溃在半行
        torn_size = self.path("torn").stat().st_size

        s2 = self.open("torn")
        self.assertEqual(len(s2), 2)
        self.assertEqual(s2.next_turn(), 1)
        # 半行必须被物理截掉，否则下一条会接在垃圾后面
        self.assertLess(self.path("torn").stat().st_size, torn_size)

        s2.append_user("c")
        s2.close()
        s3 = self.open("torn")  # 重新打开必须能读（说明新行是完整的）
        self.assertEqual(len(s3), 3)

    def test_corrupt_complete_line_refused(self) -> None:
        s = self.create("bad")
        s.append_user("a")
        s.close()
        with open(self.path("bad"), "ab") as fh:
            fh.write(b'{"seq":1,"kind":\n')  # 有换行 = 完整行，但结构坏了

        with self.assertRaises(SessionCorruptionError):
            self.store.open("bad")

    def test_seq_gap_refused(self) -> None:
        s = self.create("gap")
        s.append_user("a")
        s.close()
        with open(self.path("gap"), "ab") as fh:
            fh.write(b'{"seq":7,"kind":"user/message","message":{"role":"user","content":"x"}}\n')

        # seq 是遮蔽区间的地址，断号必须拒绝，不能"往前挪一挪"
        with self.assertRaises(SessionCorruptionError):
            self.store.open("gap")

    def test_version_mismatch_refused(self) -> None:
        d = self.store.session_dir("v9")
        d.mkdir(parents=True)
        (d / "session.jsonl").write_text(
            '{"kind":"session/header","format_version":99,"session_id":"v9",'
            '"request_key":"k","created_at":"now"}\n',
            encoding="utf-8",
        )
        with self.assertRaises(SessionUnsupportedError):
            self.store.open("v9")

    def test_missing_header_refused(self) -> None:
        d = self.store.session_dir("empty")
        d.mkdir(parents=True)
        (d / "session.jsonl").write_bytes(b"")
        with self.assertRaises(SessionCorruptionError):
            self.store.open("empty")

    def test_second_writer_is_locked(self) -> None:
        s = self.create("lock")
        s.append_user("x")  # 物化并拿锁
        with self.assertRaises(SessionLockedError):
            self.store.open("lock")

    def test_lock_released_after_close(self) -> None:
        s = self.create("lock2")
        s.append_user("x")
        s.close()
        again = self.open("lock2")  # 关掉就该能重新打开
        self.assertEqual(len(again), 1)

    def test_illegal_session_id_rejected(self) -> None:
        for bad in ("../escape", "a/b", "", "x" * 65):
            with self.assertRaises(ValueError):
                self.store.log_path(bad)

    def test_create_existing_raises(self) -> None:
        s = self.create("dup")
        s.append_user("x")
        with self.assertRaises(SessionExistsError):
            self.store.create("dup")

    def test_open_missing_raises(self) -> None:
        with self.assertRaises(SessionNotFoundError):
            self.store.open("nope")

    def test_write_failure_rolls_back(self) -> None:
        s = self.create("fail")
        s.append_user("ok")
        size_before = self.path("fail").stat().st_size

        with mock.patch("agent.session.persistence.os.fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                s.append_user("这条不该留下")

        # 文件长度回到写入前：不能留半行让下次加载当 torn tail 丢掉
        self.assertEqual(self.path("fail").stat().st_size, size_before)
        # 内存也不能有：先落盘成功才进内存，这条不变式就在这里被守住
        self.assertEqual(len(s), 1)

    def test_request_key_persisted(self) -> None:
        s = self.create("rk")
        key = s.request_key
        s.append_user("x")
        s.close()
        self.assertEqual(self.open("rk").request_key, key)

    def test_list_ids(self) -> None:
        self.create("b").append_user("x")
        self.create("a").append_user("x")
        self.assertEqual(self.store.list_ids(), ["a", "b"])


class TestRepair(_TempStoreCase):
    def _crash_inside_tool(self, sid: str, *, record_call: bool) -> None:
        """造一个"进程死在工具执行中"的日志。"""
        s = self.create(sid)
        s.append_turn_start(1)
        s.append_user("帮我发邮件")
        s.append_step_start(1, 1)
        call = ToolCall(id="c1", name="send_email", arguments={"to": "a@b.c"})
        s.append_assistant(LLMResponse(content="", tool_calls=[call]))
        if record_call:
            s.append_tool_call(call)  # 有这条 = 工具真的开始跑了
        s.close()

    def test_repair_closes_open_turn(self) -> None:
        self._crash_inside_tool("r1", record_call=True)
        s = self.open("r1")

        self.assertTrue(s.repair_report.repaired)
        self.assertEqual(s.repair_report.tool_results, 1)
        self.assertIsNone(s.dangling_turn())
        self.assertIs(s.turn_ends()[1].kind, TurnEndKind.INTERRUPTED)

    def test_repair_marks_outcome_unknown_when_started(self) -> None:
        self._crash_inside_tool("r2", record_call=True)
        s = self.open("r2")
        results = [ev for ev in s.events if ev.kind == "tool/result"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].payload["code"], "TOOL_OUTCOME_UNKNOWN")
        self.assertTrue(results[0].payload["synthetic"])
        # 提示必须告诉模型"别盲目重试"，否则它会对一个可能已下单的操作再下单
        self.assertIn("不要盲目重试", results[0].message.content)

    def test_repair_marks_not_started_when_no_call(self) -> None:
        self._crash_inside_tool("r3", record_call=False)
        s = self.open("r3")
        results = [ev for ev in s.events if ev.kind == "tool/result"]
        self.assertEqual(results[0].payload["code"], "TOOL_NOT_STARTED")
        self.assertIn("并未执行", results[0].message.content)

    def test_repair_closes_step_before_turn(self) -> None:
        self._crash_inside_tool("r4", record_call=True)
        s = self.open("r4")
        tail = [ev.kind for ev in s.events[-2:]]
        self.assertEqual(tail, ["step/end", "turn/end"])

    def test_repair_noop_when_balanced(self) -> None:
        s = self.create("ok1")
        s.append_turn_start(1)
        s.append_user("x")
        s.append_turn_end(1, TurnEnd(TurnEndKind.COMPLETED))
        s.close()
        count = len(self.open("ok1").events)
        self.assertEqual(count, 3)

    def test_repair_is_idempotent(self) -> None:
        self._crash_inside_tool("r5", record_call=True)
        first = self.open("r5")
        count = len(first.events)
        first.close()

        second = self.open("r5")
        # 第二次打开时日志已平衡，不能再补一遍（否则每开一次长三条）
        self.assertEqual(len(second.events), count)
        self.assertFalse(second.repair_report.repaired)

    def test_repair_disabled_leaves_dangling(self) -> None:
        self._crash_inside_tool("r6", record_call=True)
        s = self.store.open("r6", repair=False)
        self._opened.append(s)
        self.assertEqual(s.dangling_turn(), 1)


class TestRestoreSemantics(_TempStoreCase):
    def test_surface_generation_recomputed(self) -> None:
        s = self.create("gen")
        s.append_turn_start(1)
        s.append_user("一")
        s.append_assistant(LLMResponse(content="一答"))
        s.append_turn_end(1, TurnEnd(TurnEndKind.COMPLETED))
        s.append_summary_with_replace("摘要", 0, 3)
        self.assertEqual(s.surface_generation, 1)
        s.close()

        s2 = self.open("gen")
        # 漏算这个值，恢复后第一次请求就不会记 series 边界，前缀缓存账全错
        self.assertEqual(s2.surface_generation, 1)

    def test_memory_update_counts_as_generation(self) -> None:
        s = self.create("gen2")
        s.append_memory_baseline("记忆1", "d1")
        s.append_memory_update("记忆2", "d2", "d1")
        self.assertEqual(s.surface_generation, 1)
        s.close()
        self.assertEqual(self.open("gen2").surface_generation, 1)

    def test_messages_identical_after_restore(self) -> None:
        s = self.create("proj")
        s.append_turn_start(1)
        s.append_user("第一问")
        s.append_assistant(LLMResponse(content="第一答"))
        s.append_turn_end(1, TurnEnd(TurnEndKind.COMPLETED))
        s.append_turn_start(2)
        s.append_user("第二问")
        s.append_assistant(LLMResponse(content="第二答"))
        s.append_turn_end(2, TurnEnd(TurnEndKind.COMPLETED))
        s.append_summary_with_replace("前面聊了两轮", 0, 5)
        before = [(m.role, m.content) for m in s.derive_messages()]
        s.close()

        after = [(m.role, m.content) for m in self.open("proj").derive_messages()]
        # 投影是纯函数：同一份日志，恢复前后必须逐条相同
        self.assertEqual(before, after)

    def test_next_turn_continues(self) -> None:
        s = self.create("turns")
        s.append_turn_start(1)
        s.append_turn_end(1, TurnEnd(TurnEndKind.COMPLETED))
        s.append_turn_start(2)
        s.append_turn_end(2, TurnEnd(TurnEndKind.COMPLETED))
        s.close()
        # 编号从日志算：恢复后若从 1 重来，日志里就有两个 turn 1
        self.assertEqual(self.open("turns").next_turn(), 3)

    def test_turn_usage_survives_restore(self) -> None:
        s = self.create("usage")
        s.append_turn_start(1)
        s.append_user("q")
        s.append_assistant(
            LLMResponse(content="a", usage=TokenUsage(input_tokens=100, output_tokens=20))
        )
        s.append_turn_end(1, TurnEnd(TurnEndKind.COMPLETED), s.turn_usage(1))
        s.close()

        restored = self.open("usage")
        usage = restored.turn_usage(1)
        self.assertEqual(usage.total(), 120)
        self.assertEqual(usage.steps, 1)


class TestAgentResume(_TempStoreCase):
    def _agent(self, session) -> Agent:
        registry = __import__("agent.tools", fromlist=["ToolRegistry"]).ToolRegistry()
        return Agent(llm=MockLLM(), registry=registry, session=session)

    def test_resume_then_continue(self) -> None:
        session = self.create("chat")
        agent = self._agent(session)
        agent.run("你好")
        self.assertEqual(session.next_turn(), 2)
        session.close()

        restored = self.open("chat")
        agent2 = self._agent(restored)
        agent2.run("接着说")
        self.assertEqual(restored.next_turn(), 3)
        self.assertEqual(sorted(restored.turn_ends()), [1, 2])

    def test_resume_records_resume_header_reason(self) -> None:
        session = self.create("hdr")
        self._agent(session).run("第一句")
        session.close()

        restored = self.open("hdr")
        self._agent(restored).run("第二句")
        reasons = [
            ev.payload["reason"]
            for ev in restored.events
            if ev.kind == "request/header"
        ]
        self.assertEqual(reasons, ["initial", "resume"])

    def test_request_key_survives_restart(self) -> None:
        session = self.create("key")
        agent = self._agent(session)
        key = agent.request_key
        agent.run("x")
        session.close()

        restored = self.open("key")
        # 路由亲和键换了，"同一段对话"在 provider 那边就被打散了
        self.assertEqual(self._agent(restored).request_key, key)

    def test_history_visible_to_next_turn(self) -> None:
        session = self.create("hist")
        self._agent(session).run("记住暗号是 7788")
        session.close()

        restored = self.open("hist")
        agent = self._agent(restored)
        seen = []
        original = agent.llm.chat

        def capture(messages, tools, request_key=None):
            seen.append([m.content for m in messages])
            return original(messages, tools, request_key=request_key)

        agent.llm.chat = capture
        agent.run("暗号是多少")
        # 恢复后的请求里必须带着上一轮的历史（否则"重启即失忆"）
        self.assertTrue(any("7788" in text for text in seen[0]))


if __name__ == "__main__":
    unittest.main()
