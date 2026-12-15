"""CLI 审批器的强制确认语义（TASK-FIX-04）。

`a`（本会话内全部允许）只能豁免普通审批；`must_confirm=True` 的请求（重放守卫 /
always_confirm / 后台执行守卫）必须逐次输入 y，不能被 `always` 自动放行，也不能
借 `a` 把它记成"以后都允许"。
"""

from __future__ import annotations

import pytest

from universal_agent.interfaces.cli.cli import ConsoleApprover
from universal_agent.security.policy.permission import (
    ApprovalRequest,
    DangerLevel,
)


def _request(*, tool: str = "write_file", must_confirm: bool = False) -> ApprovalRequest:
    return ApprovalRequest(
        session_id="s",
        tool_call_id="c1",
        tool=tool,
        arguments={"path": "a.txt"},
        danger=DangerLevel.WRITE,
        reason="mode=ask",
        must_confirm=must_confirm,
    )


def _answers(monkeypatch: pytest.MonkeyPatch, *values: str) -> list[str]:
    prompts: list[str] = []
    queue = list(values)

    def fake_input(prompt: str = "") -> str:
        prompts.append(prompt)
        return queue.pop(0)

    monkeypatch.setattr("builtins.input", fake_input)
    return prompts


async def test_always_does_not_auto_approve_must_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    _answers(monkeypatch, "n")
    approver = ConsoleApprover()
    approver.always = True

    outcome = await approver.approve(_request(must_confirm=True))
    assert outcome.approved is False


async def test_must_confirm_can_be_approved_explicitly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts = _answers(monkeypatch, "y")
    approver = ConsoleApprover()
    outcome = await approver.approve(_request(must_confirm=True))
    assert outcome.approved is True
    assert len(prompts) == 1
    assert "逐次确认" in prompts[0]


async def test_a_does_not_set_always_when_must_confirm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts = _answers(monkeypatch, "a")
    approver = ConsoleApprover()
    outcome = await approver.approve(_request(must_confirm=True))
    assert outcome.approved is False
    assert approver.always is False
    assert "逐次确认" in prompts[0]


async def test_a_grants_session_always_for_normal_requests_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts = _answers(monkeypatch, "a", "y")
    approver = ConsoleApprover()

    first = await approver.approve(_request())
    assert first.approved is True
    assert approver.always is True
    assert len(prompts) == 1

    # 普通请求被 always 自动放行，不再提示。
    second = await approver.approve(_request())
    assert second.approved is True
    assert len(prompts) == 1

    # must_confirm 请求仍然必须提示，即便 always 已经是 True。
    third = await approver.approve(_request(must_confirm=True))
    assert third.approved is True
    assert len(prompts) == 2


async def test_default_enter_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _answers(monkeypatch, "")
    approver = ConsoleApprover()
    outcome = await approver.approve(_request())
    assert outcome.approved is False
