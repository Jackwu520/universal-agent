"""验收条件核验器（agent/runtime/task/acceptance.py）：直接读实际环境比对。"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from universal_agent.agent.kernel.types.goal import (
    AcceptanceCondition,
    AcceptanceKind,
    GoalAcceptance,
)
from universal_agent.agent.runtime.task.acceptance import evaluate_acceptance


def _acc(*conditions: AcceptanceCondition) -> GoalAcceptance:
    return GoalAcceptance(conditions=list(conditions), source="test", version=1)


def test_no_acceptance_or_empty_waits_for_manual_confirmation(tmp_path: Path) -> None:
    none = evaluate_acceptance(None, workspace=tmp_path)
    assert not none.passed
    assert "没有可信、可自动判断的验收条件" in none.reason
    assert "人工确认" in none.reason

    empty = evaluate_acceptance(GoalAcceptance(conditions=[]), workspace=tmp_path)
    assert not empty.passed
    assert "人工确认" in empty.reason


def test_missing_workspace_cannot_verify(tmp_path: Path) -> None:
    outcome = evaluate_acceptance(
        _acc(AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="a.txt")),
        workspace=None,
    )
    assert not outcome.passed
    assert "工作区" in outcome.reason


def test_file_exists_equals_contains(tmp_path: Path) -> None:
    target = tmp_path / "result.txt"
    missing = evaluate_acceptance(
        _acc(AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="result.txt")),
        workspace=tmp_path,
    )
    assert not missing.passed
    assert "文件不存在" in missing.reason
    assert missing.evidence == ("acceptance:file_exists:result.txt",)

    target.write_text("OK", encoding="utf-8")
    exists = evaluate_acceptance(
        _acc(AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="result.txt")),
        workspace=tmp_path,
    )
    assert exists.passed
    assert "1 项权威验收条件核验" in exists.reason

    equals = evaluate_acceptance(
        _acc(AcceptanceCondition(kind=AcceptanceKind.FILE_EQUALS, path="result.txt", value="OK")),
        workspace=tmp_path,
    )
    assert equals.passed
    wrong = evaluate_acceptance(
        _acc(
            AcceptanceCondition(kind=AcceptanceKind.FILE_EQUALS, path="result.txt", value="WRONG")
        ),
        workspace=tmp_path,
    )
    assert not wrong.passed
    assert "不一致" in wrong.reason

    contains = evaluate_acceptance(
        _acc(AcceptanceCondition(kind=AcceptanceKind.FILE_CONTAINS, path="result.txt", value="O")),
        workspace=tmp_path,
    )
    assert contains.passed
    not_contains = evaluate_acceptance(
        _acc(
            AcceptanceCondition(kind=AcceptanceKind.FILE_CONTAINS, path="result.txt", value="ZZZ")
        ),
        workspace=tmp_path,
    )
    assert not not_contains.passed
    assert "未包含" in not_contains.reason


def test_multiple_conditions_aggregate_problems_and_full_pass(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
    outcome = evaluate_acceptance(
        _acc(
            AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="a.txt"),
            AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="b.txt"),
            AcceptanceCondition(kind=AcceptanceKind.FILE_EQUALS, path="a.txt", value="beta"),
        ),
        workspace=tmp_path,
    )
    assert not outcome.passed
    assert "b.txt" in outcome.reason and "不一致" in outcome.reason
    assert len(outcome.evidence) == 3

    (tmp_path / "b.txt").write_text("ok", encoding="utf-8")
    passed = evaluate_acceptance(
        _acc(
            AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="a.txt"),
            AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="b.txt"),
            AcceptanceCondition(kind=AcceptanceKind.FILE_CONTAINS, path="a.txt", value="pha"),
        ),
        workspace=tmp_path,
    )
    assert passed.passed
    assert "3 项权威验收条件核验" in passed.reason


def test_path_escaping_workspace_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-acceptance.txt"
    outside.write_text("OK", encoding="utf-8")
    try:
        outcome = evaluate_acceptance(
            _acc(
                AcceptanceCondition(
                    kind=AcceptanceKind.FILE_EXISTS, path="../outside-acceptance.txt"
                )
            ),
            workspace=tmp_path,
        )
        assert not outcome.passed
        assert "超出工作区" in outcome.reason
    finally:
        outside.unlink(missing_ok=True)


def test_unreadable_utf8_is_reported_not_crashing(tmp_path: Path) -> None:
    (tmp_path / "bad.bin").write_bytes(b"\xff\xfe\xfa")
    outcome = evaluate_acceptance(
        _acc(AcceptanceCondition(kind=AcceptanceKind.FILE_EQUALS, path="bad.bin", value="x")),
        workspace=tmp_path,
    )
    assert not outcome.passed
    assert "读取文件" in outcome.reason


def test_condition_value_rules() -> None:
    with pytest.raises(ValidationError):
        AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="a.txt", value="x")
    with pytest.raises(ValidationError):
        AcceptanceCondition(kind=AcceptanceKind.FILE_EQUALS, path="a.txt")
    with pytest.raises(ValidationError):
        AcceptanceCondition(kind=AcceptanceKind.FILE_CONTAINS, path="a.txt")
    with pytest.raises(ValidationError):
        AcceptanceCondition(kind=AcceptanceKind.FILE_EXISTS, path="")
