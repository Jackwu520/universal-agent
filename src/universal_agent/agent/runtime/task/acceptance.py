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


@dataclass(frozen=True, slots=True)
class AcceptanceOutcome:
    """一次验收条件核验的结论。"""

    passed: bool
    reason: str
    evidence: tuple[str, ...] = ()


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


def evaluate_acceptance(
    acceptance: GoalAcceptance | None,
    *,
    workspace: Path | None,
) -> AcceptanceOutcome:
    """逐条核验权威验收条件。

    - 没有权威条件 / 条件为空 → 不能自动判断，明确返回"等待人工确认"；
    - 缺少工作区路径 → 无法读取实际环境，按未通过处理（不能伪造 verified）；
    - 全部条件满足 → passed；任一不满足 → 汇总问题并返回未通过原因。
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
    for condition in acceptance.conditions[:_EVIDENCE_LIMIT]:
        problem, label = _check_one(root, condition)
        labels.append(label)
        if problem is not None:
            problems.append(problem)

    evidence = tuple(labels)
    if problems:
        reason = "验收条件未满足：" + "；".join(problems)
        return AcceptanceOutcome(False, reason[:_REASON_MAX], evidence)
    return AcceptanceOutcome(
        True,
        f"通过 {len(labels)} 项权威验收条件核验",
        evidence,
    )


__all__ = ["AcceptanceOutcome", "evaluate_acceptance"]
