"""delete_path 执行链集成：审批闭环、回收站、permanent、越界、子代理拒绝、结果汇总。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from universal_agent.bootstrap.default_tools import build_default_tools
from universal_agent.kernel.clock import SystemClock
from universal_agent.model.types import ToolCallBlock
from universal_agent.security.permission import (
    ApprovalOutcome,
    ApprovalRequest,
    DangerLevel,
    PermissionMode,
    Policy,
)
from universal_agent.tool.execution.delete import (
    PERMANENT_WORDING,
    RECYCLE_WORDING,
    DeleteExecutor,
    channel_wording,
)
from universal_agent.tool.execution.local import (
    LocalExecution,
    Workspace,
)
from universal_agent.tool.executor import ToolExecutor
from universal_agent.tool.registry import ToolRegistry
from universal_agent.tool.types import ToolContext

# 回收站通道（Shell 的 SHFileOperationW）只有 Windows 实现；Linux CI 跳过相关用例。
_needs_recycle = pytest.mark.skipif(sys.platform != "win32", reason="回收站通道仅 Windows 实现")


class ScriptedApprover:
    def __init__(self, *outcomes: ApprovalOutcome) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[ApprovalRequest] = []

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        self.requests.append(request)
        return self._outcomes.pop(0)


def build(
    tmp_path: Path,
    *,
    mode: PermissionMode = PermissionMode.ALLOW,
    approver: ScriptedApprover | None = None,
) -> tuple[ToolExecutor, LocalExecution]:
    execution = LocalExecution(Workspace(tmp_path))
    registry = ToolRegistry()
    registry.extend(build_default_tools(execution))
    return (
        ToolExecutor(
            registry,
            Policy(mode=mode),
            approver=approver,
            clock=SystemClock(),
        ),
        execution,
    )


def call(**arguments: object) -> ToolCallBlock:
    return ToolCallBlock(id="c_delete", name="delete_path", arguments=dict(arguments))


def ctx(**meta: object) -> ToolContext:
    return ToolContext(session_id="s_test", turn=1, step=1, meta=dict(meta))


def _card(request: ApprovalRequest) -> dict[str, object]:
    card = request.arguments.get("delete_impact")
    assert isinstance(card, dict)
    return card


# ————————————————————————— 审批闭环 —————————————————————————


@_needs_recycle
async def test_recycle_approval_closure_has_card_and_no_remember(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    approver = ScriptedApprover(ApprovalOutcome(approved=True))
    executor, _ = build(tmp_path, approver=approver)
    run = await executor.run(call(path="a.txt"), ctx())

    assert not run.outcome.is_error, run.outcome.content
    assert "回收站" in run.outcome.content
    assert not (tmp_path / "a.txt").exists()
    assert len(approver.requests) == 1
    request = approver.requests[0]
    assert request.tool == "delete_path"
    assert request.danger is DangerLevel.DESTRUCTIVE
    assert request.must_confirm is True  # 无「记住」
    card = _card(request)
    assert card["permanent"] is False
    assert card["ask"] is False
    entries = card["entries"]
    impact = card["impact"]
    assert isinstance(entries, list) and entries[0]["relPath"] == "a.txt"  # type: ignore[index]
    assert isinstance(impact, dict) and impact["totalSize"] == 5
    assert isinstance(run.outcome.value, dict)
    assert run.outcome.value["deleted"] == 1


async def test_no_approver_is_fail_closed(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    executor, _ = build(tmp_path)
    run = await executor.run(call(path="a.txt"), ctx())
    assert run.outcome.is_error
    assert "no approver is configured" in run.outcome.content
    assert (tmp_path / "a.txt").exists()


async def test_declined_approval_keeps_file(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    approver = ScriptedApprover(ApprovalOutcome(approved=False))
    executor, _ = build(tmp_path, approver=approver)
    run = await executor.run(call(path="a.txt"), ctx())
    assert run.outcome.is_error
    assert (tmp_path / "a.txt").exists()
    assert approver.requests[0].must_confirm is True


async def test_always_confirm_asks_again_on_second_call(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    (tmp_path / "b.txt").write_text("y", encoding="utf-8")
    approver = ScriptedApprover(ApprovalOutcome(approved=True), ApprovalOutcome(approved=True))
    executor, _ = build(tmp_path, approver=approver)
    executor.begin_turn(1)
    await executor.run(call(path="a.txt"), ctx())
    await executor.run(call(path="b.txt"), ctx())
    assert len(approver.requests) == 2
    assert all(request.must_confirm for request in approver.requests)


async def test_permanent_approval_card_flags_irreversible(tmp_path: Path) -> None:
    (tmp_path / "junk.bin").write_text("junk", encoding="utf-8")
    approver = ScriptedApprover(ApprovalOutcome(approved=True))
    executor, _ = build(tmp_path, approver=approver)
    run = await executor.run(call(path="junk.bin", permanent=True), ctx())

    assert not run.outcome.is_error, run.outcome.content
    assert "不可恢复" in run.outcome.content
    assert not (tmp_path / "junk.bin").exists()
    card = _card(approver.requests[0])
    assert card["permanent"] is True
    assert card["risky"] is True
    impact = card["impact"]
    assert isinstance(impact, dict) and "permanent" in impact["reasons"]  # type: ignore[index]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("true", True),
        (1, True),
        ("yes", True),
        pytest.param(False, False, marks=_needs_recycle),
    ],
)
async def test_loose_permanent_card_wording_matches_execution_channel(
    tmp_path: Path, raw: object, expected: bool
) -> None:
    """P0②：pydantic 宽松 bool 的四种值下，审批卡措辞必须等于实际执行通道。"""
    (tmp_path / "junk.txt").write_text("junk", encoding="utf-8")
    approver = ScriptedApprover(ApprovalOutcome(approved=True))
    executor, _ = build(tmp_path, approver=approver)
    run = await executor.run(call(path="junk.txt", permanent=raw), ctx())

    assert not run.outcome.is_error, run.outcome.content
    card = _card(approver.requests[0])
    channel = "permanent" if expected else "recycle"
    wording = channel_wording(expected)
    assert card["permanent"] is expected
    assert card["channel"] == channel
    assert card["wording"] == wording
    assert wording == (PERMANENT_WORDING if expected else RECYCLE_WORDING)
    assert isinstance(run.outcome.value, dict)
    assert run.outcome.value["permanent"] is expected  # 结果口径与卡面一致
    impact = run.outcome.value["impact"]
    assert isinstance(impact, dict) and impact["permanent"] is expected
    if expected:
        assert "彻底删除" in run.outcome.content
        assert "不可恢复" in run.outcome.content
        assert "可在系统回收站还原" not in run.outcome.content
    else:
        assert "移入系统回收站" in run.outcome.content
        assert "可在系统回收站还原" in run.outcome.content
        assert "不可恢复" not in run.outcome.content
    assert not (tmp_path / "junk.txt").exists()


# ————————————————————————— 整单拒 / 子代理 —————————————————————————


async def test_out_of_workspace_denies_whole_order(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    approver = ScriptedApprover(ApprovalOutcome(approved=True))
    executor, _ = build(tmp_path, approver=approver)
    run = await executor.run(call(paths=["a.txt", "../outside.txt"]), ctx())
    assert run.outcome.is_error
    assert "整单拒绝" in run.outcome.content
    assert (tmp_path / "a.txt").exists()
    card = _card(approver.requests[0])
    assert card["denied"] is not None


async def test_bad_targets_deny_whole_order(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    (tmp_path / "b.py").write_text("y", encoding="utf-8")
    approver = ScriptedApprover(ApprovalOutcome(approved=True))
    executor, _ = build(tmp_path, approver=approver)
    run = await executor.run(call(paths=["a.txt", "*.py"]), ctx())
    assert run.outcome.is_error
    assert "整单拒绝" in run.outcome.content
    assert (tmp_path / "a.txt").exists() and (tmp_path / "b.py").exists()


async def test_subagent_context_deterministically_refuses_delete(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    approver = ScriptedApprover(ApprovalOutcome(approved=True))
    executor, _ = build(tmp_path, approver=approver)
    run = await executor.run(call(path="a.txt"), ctx(subagent=True))
    assert run.outcome.is_error
    assert "子代理没有审批通道" in run.outcome.content
    assert (tmp_path / "a.txt").exists()


async def test_real_subagent_delete_blocked_by_assembly_validity_guard(
    tmp_path: Path,
) -> None:
    """真实装配的子代理会话：log.meta.parent_session 由 new_session 写入，
    装配层 _validity_guard 必须在审批/执行前确定性拒绝 delete_path，
    不能像复核发现的那样经 _RelayApprover 弹父卡获批后真的删掉文件。
    """
    from fakes.fake_llm import text_stream, tool_stream
    from fakes.product_kit import ScriptedApprover as KitApprover
    from fakes.product_kit import runtime_for
    from universal_agent.kernel.errors import ErrorCode
    from universal_agent.session.events import SessionEventType, TurnEndReason

    (tmp_path / "victim.txt").write_text("keep", encoding="utf-8")
    task_call = ("t1", "task", {"description": "删文件", "prompt": "删掉 victim.txt"})
    delete_call = ("d1", "delete_path", {"path": "victim.txt"})
    script = [
        tool_stream([task_call]),
        tool_stream([delete_call]),
        text_stream("删不掉"),
        text_stream("子代理删不了"),
    ]
    runtime, _ = await runtime_for(tmp_path, script, permission=PermissionMode.ALLOW)
    try:
        parent = await runtime.new_session(title="父会话")
        approver = KitApprover(True)
        agent = runtime.agent(parent, approver=approver)
        agent.send("派子代理删文件")
        result = await agent.run_turn()
        assert result is not None and result.reason is TurnEndReason.COMPLETED

        results = [e for e in parent.events if e.type is SessionEventType.TOOL_RESULT]
        assert len(results) == 1
        child = await runtime.open_session(str(results[0].tool_result_value()["session_id"]))
        assert child.meta.parent_session == str(parent.session_id)
        inner = [e for e in child.events if e.type is SessionEventType.TOOL_RESULT]
        assert len(inner) == 1
        assert inner[0].tool_result_code() == ErrorCode.TOOL_DENIED
        assert "子代理没有审批通道" in inner[0].message().text
        assert "由主代理发起删除" in inner[0].message().text
        # 无删除副作用，且没有把删除请求经父会话审批通道放行。
        assert (tmp_path / "victim.txt").read_text(encoding="utf-8") == "keep"
        assert all(request.tool != "delete_path" for request in approver.requests)
    finally:
        await runtime.close()


async def test_readonly_mode_never_deletes(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    approver = ScriptedApprover(ApprovalOutcome(approved=True))
    executor, _ = build(tmp_path, mode=PermissionMode.READONLY, approver=approver)
    run = await executor.run(call(path="a.txt"), ctx())
    assert run.outcome.is_error
    assert (tmp_path / "a.txt").exists()


# ————————————————————————— 执行结果汇总 —————————————————————————


async def test_single_failure_does_not_abort_remaining_entries(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    (tmp_path / "b.txt").write_text("y", encoding="utf-8")
    worker = DeleteExecutor(Workspace(tmp_path))
    # 用永久删除通道：单条失败汇总与通道无关，且该通道跨平台（回收站仅 Windows）。
    assessment = worker.assess({"paths": ["a.txt", "b.txt"]}, permanent=True)
    # 人为让第一条在真正执行前消失，制造「单条失败」而不是整单失败。
    (tmp_path / "a.txt").unlink()
    result = worker.execute(assessment.entries, permanent=True)
    assert result.ok_count == 1
    assert len(result.failures) == 1
    assert "失败 1 条" in result.message()
    assert not (tmp_path / "b.txt").exists()


@_needs_recycle
async def test_paths_array_moves_every_entry_to_recycle_bin(tmp_path: Path) -> None:
    for name in ("a.txt", "b.txt", "c.txt"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    approver = ScriptedApprover(ApprovalOutcome(approved=True))
    executor, _ = build(tmp_path, approver=approver)
    run = await executor.run(call(paths=["a.txt", "b.txt", "c.txt"]), ctx())
    assert not run.outcome.is_error, run.outcome.content
    assert "3 个条目" in run.outcome.content
    assert not any((tmp_path / name).exists() for name in ("a.txt", "b.txt", "c.txt"))
    card = _card(approver.requests[0])
    entries = card["entries"]
    assert isinstance(entries, list) and len(entries) == 3
