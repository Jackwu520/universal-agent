"""编排批次工作范围（owns）与依赖图的公共纯函数（UA-CLEAN-01A）。

合并前 `bootstrap/orchestration_wiring.py`（服务层）与 `task/tools/orchestration.py`
（pydantic 参数层）各有一份实现。两者语义经 26×26 穷举 + 20000 对 fuzz 验证：

- `normalize_rel` 与工具层 `_normalize_pattern` 逐字等价；
- `_literal_prefix` 逐字等价；
- 服务层 `_normalize_pattern` 会把末尾 `'/'` 补成 `'**'`（目录通配），工具层同名
  函数**不补**，但工具层 `_owns_patterns_overlap` 在调用点自行补 `'**'`，因此
  `_owns_overlap` 可观察等价（0 差异）。

本模块统一采用「末尾 `'/'` → `'**'`」作为范围匹配与重叠判断的唯一口径；
两侧调用入口保留各自薄适配与异常文案。依赖环检测与传递闭包同样收敛到此处，
路径信息与 `ValueError("批次依赖成环：...")` 文案保持不变。
"""

from __future__ import annotations

import fnmatch
from collections.abc import Mapping, Sequence

OWN_PATTERN_MAX = 200

__all__ = [
    "OWN_PATTERN_MAX",
    "check_batch_cycles",
    "literal_prefix",
    "normalize_own_pattern",
    "normalize_rel",
    "normalize_scope_pattern",
    "owns_matches",
    "owns_overlap",
    "patterns_overlap",
    "reachable_nodes",
]


def normalize_rel(path: str) -> str:
    """把路径规范为相对工作区的 posix 文本：反斜杠→'/'、去首尾空白、去前导 './'。"""
    text = str(path).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def normalize_scope_pattern(pattern: str) -> str:
    """owns 模式规范化：`normalize_rel` + 末尾 `'/'` 视为目录通配（`src/` → `src/**`）。"""
    text = normalize_rel(pattern)
    if text.endswith("/"):
        text = text + "**"
    return text


def owns_matches(owns: Sequence[str], rel: str) -> bool:
    """`rel`（相对工作区 posix 路径）是否落在 owns 任一模式内。

    匹配口径写清：每个 owns 元素是 **posix glob**，用 `fnmatch.fnmatchcase` 对
    `normalize_rel(rel)` 逐条匹配（区分大小写）。fnmatch 的 `*` 会跨越 `/`（例如
    `src/*` 也匹配 `src/a/b.py`）；需要严格单层时用 `src/*/*.py` 之类写法。以 `/` 结尾
    的模式按目录通配处理（`src/` 等价 `src/**`）。空 owns 列表不匹配任何路径。
    """
    target = normalize_rel(rel)
    if not target:
        return False
    for pattern in owns:
        normalized = normalize_scope_pattern(pattern)
        if normalized and fnmatch.fnmatchcase(target, normalized):
            return True
    return False


def literal_prefix(pattern: str) -> tuple[str, bool]:
    """返回 (首个通配符之前的字面前缀, 是否含通配符)。"""
    for index, char in enumerate(pattern):
        if char in "*?[":
            return pattern[:index], True
    return pattern, False


def patterns_overlap(left: str, right: str) -> bool:
    """两个 owns glob 是否可能匹配同一路径（保守判断：证据不足时按重叠处理）。"""
    a = normalize_scope_pattern(left)
    b = normalize_scope_pattern(right)
    if not a or not b:
        return False
    if a == b:
        return True
    pa, wa = literal_prefix(a)
    pb, wb = literal_prefix(b)
    if pa == pb:
        return True
    if pb.startswith(pa) and (pa.endswith("/") or wa):
        return True
    if pa.startswith(pb) and (pb.endswith("/") or wb):
        return True
    return False


def owns_overlap(left: Sequence[str], right: Sequence[str]) -> bool:
    return any(patterns_overlap(a, b) for a in left for b in right)


def normalize_own_pattern(batch_id: str, pattern: object, max_len: int = OWN_PATTERN_MAX) -> str:
    """校验并规范化单个 owns 元素；违规抛中文 `ValueError`（保留两侧原有文案）。"""
    if not isinstance(pattern, str):
        raise ValueError(f"批次 {batch_id} 的 owns 元素必须是字符串")
    text = pattern.strip()
    if not text or len(text) > max_len:
        raise ValueError(f"批次 {batch_id} 的 owns 元素必须为 1..{max_len} 个字符")
    if ".." in text:
        raise ValueError(f"批次 {batch_id} 的 owns 元素不能包含 '..'：{pattern!r}")
    normalized = normalize_rel(text)
    if normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
        raise ValueError(f"批次 {batch_id} 的 owns 元素必须是相对工作区的路径模式：{pattern!r}")
    return normalized


def reachable_nodes(deps: Mapping[str, Sequence[str]], start: str) -> set[str]:
    """沿依赖边求 `start` 的传递依赖集合（不含自身）。"""
    seen: set[str] = set()
    frontier = list(deps.get(start, ()))
    while frontier:
        current = frontier.pop()
        if current in seen:
            continue
        seen.add(current)
        frontier.extend(deps.get(current, ()))
    return seen


def check_batch_cycles(deps: Mapping[str, Sequence[str]], order: Sequence[str]) -> None:
    """按 `order` 遍历依赖图做 DFS 环检测；成环时抛含完整循环路径的 `ValueError`。"""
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
