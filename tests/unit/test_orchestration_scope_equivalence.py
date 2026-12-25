"""编排范围匹配与依赖环检测的行为对照测试（UA-CLEAN-01A）。

冻结修前两份实现的实际语义（不是按函数名推断）：
- `bootstrap/orchestration_wiring.py`（服务层 O）
- `task/tools/orchestration.py`（工具层 OT）

其中 `_normalize_pattern` 同名不同义（O 把末尾 `'/'` 补成 `'**'`，OT 不补），
但 `_owns_overlap` 在 26×26 穷举与 20000 对 fuzz 中可观察等价（审计 `cmp_orch2.py` /
`fuzz_orch.py`）。本测试把两份原实现的语义逐项固化，重构后两侧薄适配必须与
「修前参考实现」零差异，防止以合并为名改变 owns 边界或错误文案。
"""

from __future__ import annotations

import fnmatch
import itertools
from collections.abc import Mapping, Sequence

import pytest

from universal_agent.bootstrap import orchestration_wiring as wiring
from universal_agent.task.tools import orchestration as tools

# —— 修前参考实现：逐字来自 main 72b61b8 ——


def _ref_normalize_rel(path: str) -> str:
    text = str(path).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _ref_wiring_normalize_pattern(pattern: str) -> str:
    text = _ref_normalize_rel(pattern)
    if text.endswith("/"):
        text = text + "**"
    return text


def _ref_tools_normalize_pattern(pattern: str) -> str:
    text = pattern.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _ref_literal_prefix(pattern: str) -> tuple[str, bool]:
    for index, char in enumerate(pattern):
        if char in "*?[":
            return pattern[:index], True
    return pattern, False


def _ref_wiring_patterns_overlap(left: str, right: str) -> bool:
    a = _ref_wiring_normalize_pattern(left)
    b = _ref_wiring_normalize_pattern(right)
    if not a or not b:
        return False
    if a == b:
        return True
    pa, wa = _ref_literal_prefix(a)
    pb, wb = _ref_literal_prefix(b)
    if pa == pb:
        return True
    if pb.startswith(pa) and (pa.endswith("/") or wa):
        return True
    if pa.startswith(pb) and (pb.endswith("/") or wb):
        return True
    return False


def _ref_tools_patterns_overlap(left: str, right: str) -> bool:
    a = _ref_tools_normalize_pattern(left)
    b = _ref_tools_normalize_pattern(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if a.endswith("/"):
        a = a + "**"
    if b.endswith("/"):
        b = b + "**"
    pa, wa = _ref_literal_prefix(a)
    pb, wb = _ref_literal_prefix(b)
    if pa == pb:
        return True
    if pb.startswith(pa) and (pa.endswith("/") or wa):
        return True
    if pa.startswith(pb) and (pb.endswith("/") or wb):
        return True
    return False


def _ref_owns_matches(owns: Sequence[str], rel: str) -> bool:
    target = _ref_normalize_rel(rel)
    if not target:
        return False
    for pattern in owns:
        normalized = _ref_wiring_normalize_pattern(pattern)
        if normalized and fnmatch.fnmatchcase(target, normalized):
            return True
    return False


def _ref_check_cycles(deps: Mapping[str, Sequence[str]], order: Sequence[str]) -> None:
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(node: str) -> None:
        current = state.get(node, 0)
        if current == 1:
            cycle = " -> ".join([*stack[stack.index(node) :], node])
            raise ValueError(f"批次依赖成环：{cycle}")
        if current == 2:
            return
        state[node] = 1
        stack.append(node)
        for dep in deps.get(node, ()):
            visit(dep)
        stack.pop()
        state[node] = 2

    for node in order:
        visit(node)


def _ref_reachable(deps: Mapping[str, Sequence[str]], start: str) -> set[str]:
    seen: set[str] = set()
    frontier = list(deps.get(start, ()))
    while frontier:
        current = frontier.pop()
        if current in seen:
            continue
        seen.add(current)
        frontier.extend(deps.get(current, ()))
    return seen


def _ref_normalize_own_pattern(batch_id: str, pattern: object, max_len: int) -> str:
    if not isinstance(pattern, str):
        raise ValueError(f"批次 {batch_id} 的 owns 元素必须是字符串")
    text = pattern.strip()
    if not text or len(text) > max_len:
        raise ValueError(f"批次 {batch_id} 的 owns 元素必须为 1..{max_len} 个字符")
    if ".." in text:
        raise ValueError(f"批次 {batch_id} 的 owns 元素不能包含 '..'：{pattern!r}")
    normalized = _ref_normalize_rel(text)
    if normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
        raise ValueError(f"批次 {batch_id} 的 owns 元素必须是相对工作区的路径模式：{pattern!r}")
    return normalized


# —— 输入集合：覆盖所有规定场景 ——

PATTERNS = [
    # 普通文件 / 目录
    "README.md",
    "src/a.py",
    "src/a",
    "src",
    "docs/x.md",
    # 末尾斜杠（目录通配）
    "src/",
    "./src/",
    "src\\a\\",
    "a/b/",
    "SRC/",
    # 单星号 / 双星号 / 字符类 / 问号
    "src/*",
    "src/*.py",
    "src/*/",
    "src/**",
    "**",
    "src/**/*.py",
    "?",
    "[ab]",
    "src/[ab].py",
    # 相对路径规范化 / Windows 与 POSIX
    "./src/a.py",
    "././src/a.py",
    ".\\src\\a.py",
    "src\\a\\b.py",
    "src/a/b/c.py",
    # 边界与非法输入
    "",
    " ",
    "..",
    "../a",
    "/abs/a.py",
    "C:/abs/a.py",
]

OWN_MATCH_CASES = [
    (["src/a/**"], "src/a/x.py", True),
    (["src/a/**"], "./src/a/nested/y.py", True),
    (["src/a/**"], "src\\a\\z.py", True),
    (["src/a/"], "src/a/deep/f.py", True),
    (["src/"], "src/a.py", True),
    (["src/"], "src/", True),
    (["src/*/"], "src/a.py", False),
    (["docs/*.md"], "docs/readme.md", True),
    (["src/a/**"], "src/b/x.py", False),
    (["src/models.py"], "src/models.py", True),
    (["src/a/**"], "", False),
    ([], "src/a.py", False),
    (["src/a/*.py"], "src/a/nested/x.py", True),
    (["src/A.py"], "src/a.py", False),
    (["", "src/a.py"], "src/a.py", True),
]

# 无环图、单节点、自循环、多节点循环、分支依赖、重复依赖、正常拓扑、空集合、未知依赖
CYCLE_GRAPHS: list[tuple[dict[str, list[str]], list[str]]] = [
    ({}, []),
    ({"a": []}, ["a"]),
    ({"a": [], "b": ["a"], "c": ["b"]}, ["a", "b", "c"]),
    ({"a": ["b"], "b": ["a"]}, ["a", "b"]),
    ({"a": ["a"]}, ["a"]),
    ({"a": ["b"], "b": ["c"], "c": ["a"]}, ["a", "b", "c"]),
    ({"a": [], "b": [], "c": ["a", "b"]}, ["a", "b", "c"]),
    ({"a": ["c", "b", "b"], "b": ["c"], "c": ["d"], "d": ["a"]}, ["a", "b", "c", "d"]),
    ({"a": ["missing"]}, ["a"]),
    ({"a": ["b"], "b": ["a"], "c": []}, ["c", "a", "b"]),
]

OWN_PATTERN_INPUTS = [
    "src/a.py",
    "./src/a/**",
    "src/",
    "  src\\a\\  ",
    "",
    "   ",
    "x" * 201,
    "../escape",
    "/abs/x",
    "C:/abs/x",
    123,
    None,
]


def _outcome(fn: object, *args: object) -> tuple[str, object]:
    try:
        return ("ok", fn(*args))  # type: ignore[operator]
    except ValueError as exc:
        return ("ValueError", str(exc))


def test_normalize_pattern_semantics_are_frozen() -> None:
    """同名不同义在修前即存在，合并后两侧各自薄适配必须保持各自口径。"""
    for pattern in PATTERNS:
        assert wiring._normalize_pattern(pattern) == _ref_wiring_normalize_pattern(pattern)
        assert tools._normalize_pattern(pattern) == _ref_tools_normalize_pattern(pattern)
        assert wiring.normalize_rel(pattern) == _ref_normalize_rel(pattern)
        assert tools._normalize_pattern(pattern) == _ref_normalize_rel(pattern)
        assert wiring._literal_prefix(pattern) == _ref_literal_prefix(pattern)
        assert tools._literal_prefix(pattern) == _ref_literal_prefix(pattern)

    diffs = [
        (p, wiring._normalize_pattern(p), tools._normalize_pattern(p))
        for p in PATTERNS
        if wiring._normalize_pattern(p) != tools._normalize_pattern(p)
    ]
    assert {d[0] for d in diffs} >= {"src/", "./src/", "src\\a\\", "a/b/"}


def test_pairwise_overlap_matches_frozen_references_and_each_other() -> None:
    """26×26=676 对穷举：两侧与原实现零差异，且可观察结果等价。"""
    pairs = list(itertools.product(PATTERNS, repeat=2))
    for a, b in pairs:
        assert wiring._patterns_overlap(a, b) is _ref_wiring_patterns_overlap(a, b)
        assert tools._owns_patterns_overlap(a, b) is _ref_tools_patterns_overlap(a, b)
        assert wiring._patterns_overlap(a, b) is tools._owns_patterns_overlap(a, b)
        assert wiring._owns_overlap([a], [b]) is tools._owns_overlap([a], [b])

    multi_cases = [
        (["src/", "docs/*.md"], ["src/a.py", "docs/x.md"]),
        (["src/**", "src/a.py"], ["README.md"]),
        ([], ["src/a.py"]),
        (["src/a/**"], []),
    ]
    for left, right in multi_cases:
        assert wiring._owns_overlap(left, right) is tools._owns_overlap(left, right)
        assert wiring._owns_overlap(left, right) is any(
            _ref_wiring_patterns_overlap(a, b) for a in left for b in right
        )


def test_owns_matches_matches_frozen_reference() -> None:
    for owns, rel, expected in OWN_MATCH_CASES:
        assert _ref_owns_matches(owns, rel) is expected
        assert wiring.owns_matches(owns, rel) is expected


def test_cycle_detection_matches_frozen_reference() -> None:
    """输入结构差异（deps+order vs batches）由薄适配吸收，图算法核心行为一致。"""
    for graph, order in CYCLE_GRAPHS:
        expected = _outcome(_ref_check_cycles, graph, order)
        got_wiring = _outcome(wiring._check_cycles, graph, order)
        batches = [
            tools.BatchSpec(id=node, title=node, spec=node, depends_on=graph[node])
            for node in order
        ]
        got_tools = _outcome(tools._check_cycles, batches)
        assert got_wiring == expected
        assert got_tools == expected


def test_transitive_reachability_allows_overlap_only_with_ordering() -> None:
    """两处 reachable 闭包等价：交叉 owns 需存在传递依赖（而非仅直接依赖）。"""
    chain = [
        {"id": "b1", "title": "t1", "spec": "s1", "owns": ["src/a.py"], "depends_on": []},
        {"id": "b2", "title": "t2", "spec": "s2", "owns": ["docs/"], "depends_on": ["b1"]},
        {"id": "b3", "title": "t3", "spec": "s3", "owns": ["src/**"], "depends_on": ["b2"]},
    ]
    assert len(wiring.validate_batches(chain)) == 3
    assert (
        len(
            tools.OrchestrationPlanArgs.model_validate(
                {"title": "T", "goal": "G", "batches": chain}
            ).batches
        )
        == 3
    )


def test_own_pattern_validation_matches_frozen_reference() -> None:
    """两侧 owns 校验的异常类型与中文文案逐项对照。"""
    for raw in OWN_PATTERN_INPUTS:
        expected = _outcome(_ref_normalize_own_pattern, "b1", raw, 200)
        assert _outcome(wiring._normalize_own_pattern, "b1", raw) == expected
        if isinstance(raw, str):
            got_tools = _outcome(tools._check_own_pattern, "b1", raw)
            if expected[0] == "ok":
                assert got_tools == ("ok", None)
            else:
                assert got_tools == expected


def test_batch_graph_validation_error_semantics_preserved() -> None:
    """服务层 validate_batches 与工具层 OrchestrationPlanArgs 的规则/文案对照。"""
    valid = [
        {"id": "b1", "title": "t1", "spec": "s1", "owns": ["src/"], "depends_on": []},
        {"id": "b2", "title": "t2", "spec": "s2", "owns": ["src/a.py"], "depends_on": ["b1"]},
    ]
    assert len(wiring.validate_batches(valid)) == 2
    assert (
        len(
            tools.OrchestrationPlanArgs.model_validate(
                {"title": "T", "goal": "G", "batches": valid}
            ).batches
        )
        == 2
    )

    conflict = [
        {"id": "b1", "title": "t1", "spec": "s1", "owns": ["src/a.py"], "depends_on": []},
        {"id": "b2", "title": "t2", "spec": "s2", "owns": ["src/**"], "depends_on": []},
    ]
    with pytest.raises(ValueError, match="owns 有交叉，但两者之间没有（传递）依赖关系"):
        wiring.validate_batches(conflict)
    with pytest.raises(ValueError, match="owns 有交叉，但两者之间没有（传递）依赖关系"):
        tools.OrchestrationPlanArgs.model_validate({"title": "T", "goal": "G", "batches": conflict})

    cyclic = [
        {"id": "b1", "title": "t1", "spec": "s1", "depends_on": ["b2"]},
        {"id": "b2", "title": "t2", "spec": "s2", "depends_on": ["b1"]},
    ]
    with pytest.raises(ValueError, match="批次依赖成环：b1 -> b2 -> b1"):
        wiring.validate_batches(cyclic)
    with pytest.raises(ValueError, match="批次依赖成环：b1 -> b2 -> b1"):
        tools.OrchestrationPlanArgs.model_validate({"title": "T", "goal": "G", "batches": cyclic})
