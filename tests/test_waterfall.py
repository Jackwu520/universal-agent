"""waterfall 的语义测试：洋葱顺序、短路、next() 只能一次。"""

from __future__ import annotations

import unittest

from agent.tools.waterfall import run_waterfall


class TestWaterfall(unittest.TestCase):
    def test_onion_order(self):
        log: list[str] = []

        def outer(ctx, nxt):
            log.append("outer-in")
            value = nxt()
            log.append("outer-out")
            return value

        def inner(ctx, nxt):
            log.append("inner-in")
            value = nxt()
            log.append("inner-out")
            return value

        result = run_waterfall([outer, inner], "ctx", lambda v: (log.append("terminal"), v + "!")[1])
        self.assertEqual(result, "ctx!")
        self.assertEqual(
            log, ["outer-in", "inner-in", "terminal", "inner-out", "outer-out"]
        )

    def test_empty_stages_goes_straight_to_terminal(self):
        self.assertEqual(run_waterfall([], 1, lambda v: v * 10), 10)

    def test_not_calling_next_is_a_veto(self):
        reached: list[str] = []

        def blocker(ctx, nxt):
            return "denied"  # 不调 next()

        def never(ctx, nxt):
            reached.append("should not happen")
            return nxt()

        result = run_waterfall([blocker, never], None, lambda v: "terminal")
        self.assertEqual(result, "denied")
        self.assertEqual(reached, [])

    def test_next_can_only_be_called_once(self):
        def greedy(ctx, nxt):
            nxt()
            return nxt()

        with self.assertRaises(RuntimeError):
            run_waterfall([greedy], None, lambda v: "ok")

    def test_all_stages_see_the_same_context_object(self):
        seen: list[int] = []
        ctx = {"n": 0}

        def first(c, nxt):
            seen.append(id(c))
            c["n"] += 1
            return nxt()

        def second(c, nxt):
            seen.append(id(c))
            c["n"] += 1
            return nxt()

        run_waterfall([first, second], ctx, lambda v: v["n"])
        self.assertEqual(len(set(seen)), 1)  # 同一个对象，不是逐层拷贝
        self.assertEqual(ctx["n"], 2)


if __name__ == "__main__":
    unittest.main()
