"""权威验收条件的核验器（FIX-R1）：直接读取实际环境，与可信条件比较。

设计约束（写在这里防止以后有人"顺手"改坏）：

- **期望值只能来自权威验收条件**（用户/可信创建入口提供的 `GoalAcceptance`），
  绝不拿模型自己的写入参数、模型声明或工具回显当作期望结果；
- **直接读实际环境**：文件是否存在、内容是否完全匹配、是否包含必要文本，全部由
  本核验器读盘判断，不信任模型转述；
- **没有通用 shell 条件**：第一版只有少量确定性声明式条件，不执行任意命令；
- **路径限制在工作区内**：相对路径解析后必须仍位于会话工作区根目录下（防目录穿越）；
- **不硬编码**：不针对任何测试文件名或固定内容做特判，条件全部由入参驱动。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import assert_never

from universal_agent.agent.kernel.types.goal import (
    AcceptanceCondition,
    AcceptanceKind,
    GoalAcceptance,
)

_REASON_MAX = 480
_EVIDENCE_LIMIT = 20
_EVIDENCE_ITEM_MAX = 200

# 证据新旧程度：默认 unknown，只有调用方给出可核对的基线时才推导，不伪造。
FRESHNESS_CREATED_THIS_ROUND = "created_this_round"
FRESHNESS_UPDATED_THIS_ROUND = "updated_this_round"
FRESHNESS_PREEXISTING = "preexisting"
FRESHNESS_UNKNOWN = "unknown"

# 本轮执行证据（来自 service.execution_evidence_for 的投影值）。FIX-02：
# 只有 write 档位成功写入产生的 created/updated 能支撑"本轮生成"的交付语义；
# `executed` 只证明命令执行过（shell 成功退出不证明交付产物已生成），
# unknown/空一律不足以解除基线相同的怀疑。
_FRESH_EXECUTION_STATES = frozenset(
    {"created", "updated"}
)


@dataclass(frozen=True, slots=True)
class AcceptanceOutcome:
    """一次验收条件核验的结论。"""

    passed: bool
    reason: str
    evidence: tuple[str, ...] = ()
    freshness: str = FRESHNESS_UNKNOWN


def _label(condition: AcceptanceCondition) -> str:
    return f"acceptance:{condition.kind.value}:{condition.path}"[:_EVIDENCE_ITEM_MAX]


def _resolve_within(root: Path, raw_path: str) -> Path | None:
    """把验收条件里的路径解析到工作区内；越界（含绝对路径逃逸）返回 None。"""
    try:
        candidate = (root / raw_path).resolve()
        candidate.relative_to(root)
    except (OSError, ValueError):
        return None
    return candidate


def _check_one(root: Path, condition: AcceptanceCondition) -> tuple[str | None, str]:
    """检查一条条件：返回 (问题描述或 None, 证据标签)。"""
    label = _label(condition)
    target = _resolve_within(root, condition.path)
    if target is None:
        return f"验收条件路径超出工作区：{condition.path}", label
    if condition.kind is AcceptanceKind.FILE_EXISTS:
        if target.is_file():
            return None, label
        return f"文件不存在：{condition.path}", label
    if not target.is_file():
        return f"文件不存在：{condition.path}", label
    try:
        actual = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"读取文件 {condition.path} 失败（{type(exc).__name__}）", label
    expected = condition.value or ""
    if condition.kind is AcceptanceKind.FILE_EQUALS:
        if actual == expected:
            return None, label
        return f"文件 {condition.path} 的内容与验收条件不一致", label
    if condition.kind is AcceptanceKind.FILE_CONTAINS:
        if expected in actual:
            return None, label
        return f"文件 {condition.path} 未包含验收条件要求的内容", label
    assert_never(condition.kind)


def _baseline_key(raw_path: str) -> str:
    """把条件里的相对路径规范成基线键（Windows 分隔符与 ./ 前缀）。"""
    key = raw_path.replace("\\", "/")
    while key.startswith("./"):
        key = key[2:]
    return key


def _current_sha256(target: Path) -> str | None:
    """读取当前内容指纹；不可读返回 None（不伪造"已变化"的证据）。"""
    try:
        return hashlib.sha256(target.read_bytes()).hexdigest()
    except (OSError, ValueError):
        return None


def _freshness_one(
    root: Path,
    condition: AcceptanceCondition,
    baseline: Mapping[str, str | None] | None,
) -> str:
    """按基线判断单个条件指向的文件相对基线的新旧程度。

    基线值为 `None` 表示基线时该路径不存在；非 `None` 是当时的 sha256。
    当前指纹与基线相同 → preexisting（内容未变）；不同 → updated_this_round；
    基线不存在但现在有文件 → created_this_round。不可读/越界/无基线键 → unknown。
    """
    if baseline is None:
        return FRESHNESS_UNKNOWN
    key = _baseline_key(condition.path)
    if key not in baseline:
        return FRESHNESS_UNKNOWN
    target = _resolve_within(root, condition.path)
    if target is None or not target.is_file():
        return FRESHNESS_UNKNOWN
    base = baseline[key]
    current = _current_sha256(target)
    if current is None:
        return FRESHNESS_UNKNOWN
    if base is None:
        return FRESHNESS_CREATED_THIS_ROUND
    if current != base:
        return FRESHNESS_UPDATED_THIS_ROUND
    return FRESHNESS_PREEXISTING


def _aggregate_freshness(values: Sequence[str]) -> str:
    """保守聚合：只要有一条指向未变化/未知文件，就不能声称"本轮生成"。"""
    if not values:
        return FRESHNESS_UNKNOWN
    if any(value == FRESHNESS_PREEXISTING for value in values):
        return FRESHNESS_PREEXISTING
    if any(value == FRESHNESS_UNKNOWN for value in values):
        return FRESHNESS_UNKNOWN
    if any(value == FRESHNESS_CREATED_THIS_ROUND for value in values):
        return FRESHNESS_CREATED_THIS_ROUND
    if all(value == FRESHNESS_UPDATED_THIS_ROUND for value in values):
        return FRESHNESS_UPDATED_THIS_ROUND
    return FRESHNESS_UNKNOWN


def evaluate_acceptance(
    acceptance: GoalAcceptance | None,
    *,
    workspace: Path | None,
    baseline_snapshot: Mapping[str, str | None] | None = None,
    require_fresh: bool = False,
    execution_evidence: Mapping[str, str] | None = None,
) -> AcceptanceOutcome:
    """逐条核验权威验收条件。

    - 没有权威条件 / 条件为空 → 不能自动判断，明确返回"等待人工确认"；
    - 缺少工作区路径 → 无法读取实际环境，按未通过处理（不能伪造 verified）；
    - 全部条件满足 → passed；任一不满足 → 汇总问题并返回未通过原因；
    - `baseline_snapshot` 默认只影响 `freshness`（历史行为兼容）。仅当显式
      `require_fresh=True`（本轮交付语义）且该路径有基线时，freshness 才真正参与
      判定：内容指纹与基线一致（未变化）且没有本轮执行证据 → 判为未通过/待核验；
    - `execution_evidence` 是 `service.execution_evidence_for` 投影出的路径→状态，
      只接受确定性工具事件，不接受模型自报。
    """
    if acceptance is None or not acceptance.conditions:
        return AcceptanceOutcome(False, "目标没有可信、可自动判断的验收条件，等待人工确认")
    if workspace is None:
        return AcceptanceOutcome(False, "缺少工作区路径，无法读取实际环境核验验收条件")

    try:
        root = Path(workspace).resolve()
    except OSError as exc:
        return AcceptanceOutcome(False, f"工作区路径不可用（{type(exc).__name__}）")

    problems: list[str] = []
    labels: list[str] = []
    freshness: list[str] = []
    evidence_by_path = execution_evidence or {}
    for condition in acceptance.conditions[:_EVIDENCE_LIMIT]:
        problem, label = _check_one(root, condition)
        labels.append(label)
        key = _baseline_key(condition.path)
        fresh = _freshness_one(root, condition, baseline_snapshot)
        freshness.append(fresh)
        if problem is not None:
            problems.append(problem)
        # 本轮交付语义：内容与基线完全相同且没有可核对的本轮执行证据 → 待核验。
        # 没有基线 / 基线没有该路径 / require_fresh=False 时保持原有"只作信息"行为。
        if (
            require_fresh
            and baseline_snapshot is not None
            and key in baseline_snapshot
            and fresh == FRESHNESS_PREEXISTING
            and evidence_by_path.get(key) not in _FRESH_EXECUTION_STATES
        ):
            problems.append(
                f"交付产物 {condition.path} 与基线内容一致且无本轮执行证据，不能判为本轮生成"
            )

    evidence = tuple(labels)
    outcome_freshness = _aggregate_freshness(freshness)
    if problems:
        reason = "验收条件未满足：" + "；".join(problems)
        return AcceptanceOutcome(False, reason[:_REASON_MAX], evidence, outcome_freshness)
    return AcceptanceOutcome(
        True,
        f"通过 {len(labels)} 项权威验收条件核验",
        evidence,
        outcome_freshness,
    )


__all__ = [
    "FRESHNESS_CREATED_THIS_ROUND",
    "FRESHNESS_PREEXISTING",
    "FRESHNESS_UNKNOWN",
    "FRESHNESS_UPDATED_THIS_ROUND",
    "AcceptanceOutcome",
    "evaluate_acceptance",
]
